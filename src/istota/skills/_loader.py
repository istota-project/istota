"""Skill discovery, manifest loading, and doc loading.

Three ways a skill is described:
1. Directory-based: each skill is a subdirectory with skill.md (YAML frontmatter
   for metadata). Optional skill.toml for backward compat / operator overrides.
2. Plugin: a package another distribution installs, registered in the
   ``istota.skills`` entry-point group, with skill.md in the package directory
   and no skill.toml fallback (``discover_plugin_skills``).
3. Legacy: flat _index.toml + *.md files in a single directory.

Layers, lowest first (later wins, see ``load_skill_index`` for the exceptions):
1. Legacy: config/skills/_index.toml
2. Bundled: src/istota/skills/*/skill.md
3. Plugins: the ``istota.skills`` entry points, never over a bundled name
4. Operator: config/skills/*/skill.md (or skill.toml)
"""

import copy
import errno
import hashlib
import importlib
import json
import logging
import os
import re
import stat
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from istota.lib.markdown_headings import demote_headings
from istota.lib.skill_module import (
    PLUGIN_SECRET_KEY_RE,
    PLUGIN_SERVICE_RE,
    bundled_skill_module,
    find_plugin_spec,
    plugin_entry_points,
    plugin_name_problem,
    same_dir,
    valid_plugin_value,
)
from istota.sandbox.confined import open_dir as open_overlay_dir  # noqa: F401 - re-exported for its callers

from ._types import EnvSpec, PluginProblem, SkillMeta, is_plugin

logger = logging.getLogger("istota.skills_loader")

# Path to bundled skills (sibling directories of this file)
_BUNDLED_SKILLS_DIR = Path(__file__).parent


def _parse_env_specs(data: list[dict]) -> list[EnvSpec]:
    """Parse [[env]] entries from a skill.toml into EnvSpec objects."""
    from istota.skills._env import model_credential_spec

    specs = []
    for entry in data:
        spec = EnvSpec(
            var=entry.get("var", ""),
            source=entry.get("from", ""),
            config_path=entry.get("config_path", ""),
            when=entry.get("when", ""),
            template=entry.get("template", ""),
            user_path_fn=entry.get("user_path_fn", ""),
            service=entry.get("service", ""),
            key=entry.get("key", ""),
            sensitive=bool(entry.get("sensitive", False)),
            by_name=bool(entry.get("by_name", False)),
            admin_only=bool(entry.get("admin_only", False)),
            proxy_only=bool(entry.get("proxy_only", False)),
            fallback_var=entry.get("fallback_var", ""),
            gate_has_discovered_calendars=bool(
                entry.get("gate_has_discovered_calendars", False)
            ),
        )
        # A model credential reaches a skill only as `model_caller_env`'s
        # copy, so a manifest naming one loses that entry, not the skill.
        if model_credential_spec(spec):
            logger.warning(
                "env_spec_refused var=%s config_path=%s: a skill manifest may not "
                "name a model credential", spec.var, spec.config_path,
            )
            continue
        specs.append(spec)
    return specs


def _parse_frontmatter(md_path: Path) -> dict | None:
    """Parse YAML frontmatter from a skill.md file.

    Supports a minimal subset: scalar values, booleans, inline YAML lists
    [a, b, c], and JSON-encoded values (for env specs).
    Returns parsed dict or None if no frontmatter found or parse error.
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
    yaml_text = text[3:end].strip()
    try:
        data = {}
        lines = yaml_text.split("\n")
        idx = 0
        while idx < len(lines):
            line = lines[idx].strip()
            idx += 1
            if not line or line.startswith("#"):
                continue
            colon = line.find(":")
            if colon == -1:
                continue
            key = line[:colon].strip()
            value = line[colon + 1:].strip()
            # Block-style list (key: on its own line, then `- item` lines).
            # The minimal parser otherwise only understands inline [a, b] lists,
            # so a block list would silently parse to "" and any gate keyed on
            # it (e.g. requires_capability) would fail OPEN. Consume the block.
            if value == "":
                items = []
                while idx < len(lines) and lines[idx].strip().startswith("- "):
                    items.append(lines[idx].strip()[2:].strip().strip("'\""))
                    idx += 1
                if items:
                    data[key] = items
                else:
                    data[key] = ""  # genuinely empty scalar (prior behavior)
                continue
            # Parse booleans
            if value.lower() == "true":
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
                logger.warning("Malformed list in frontmatter key %r: %s", key, value[:50])
            else:
                data[key] = value.strip("'\"")
        return data if data else None
    except Exception as e:
        logger.warning("Failed to parse frontmatter in %s: %s", md_path, e)
        return None


def _strip_frontmatter(text: str) -> str:
    """Remove YAML frontmatter from markdown text."""
    if not text.startswith("---"):
        return text
    end = text.find("\n---", 3)
    if end == -1:
        return text
    return text[end + 4:].lstrip("\n")


def _shared_room_value(raw: object) -> str:
    """``"safe"`` only when the manifest says exactly that; else ``"private"``."""
    return "safe" if raw == "safe" else "private"


def _egress_value(raw: object) -> str:
    """``"local"`` only when the manifest says exactly that; else ``"external"``."""
    return "local" if raw == "local" else "external"


def _load_skill_meta(skill_dir: Path, *, toml_fallback: bool = True) -> SkillMeta | None:
    """Load skill metadata from a directory.

    Primary source is YAML frontmatter in skill.md. Falls back to skill.toml
    for any fields not present in frontmatter (backward compat for operator
    overrides). Returns None if neither file exists.

    ``toml_fallback=False`` reads no skill.toml at all, so a skill.md with no
    frontmatter is None: a plugin package is described by its skill.md alone.
    """
    md_path = skill_dir / "skill.md"
    toml_path = skill_dir / "skill.toml"

    fm = _parse_frontmatter(md_path)
    toml_data: dict = {}

    if toml_fallback and toml_path.exists():
        try:
            with open(toml_path, "rb") as f:
                toml_data = tomllib.load(f)
        except Exception as e:
            logger.warning("Failed to parse %s: %s", toml_path, e)

    if not fm and not toml_data:
        return None

    def _get(key: str, default=None):
        """Get from frontmatter first, then toml fallback."""
        if fm and key in fm:
            return fm[key]
        return toml_data.get(key, default)

    def _get_bool(key: str, default: bool = False) -> bool:
        val = _get(key, default)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.lower() == "true"
        return default

    def _get_list(key: str) -> list:
        val = _get(key, [])
        return val if isinstance(val, list) else []

    # Frontmatter uses "triggers" for keywords
    keywords = _get_list("triggers") if (fm and "triggers" in fm) else _get_list("keywords")

    # Env specs: frontmatter uses JSON array in "env" field, toml uses [[env]]
    env_raw = _get("env", [])
    if isinstance(env_raw, list) and env_raw and isinstance(env_raw[0], dict):
        env_specs = _parse_env_specs(env_raw)
    else:
        env_specs = []

    return SkillMeta(
        name=skill_dir.name,
        description=_get("description", "") or "",
        always_include=_get_bool("always_include"),
        admin_only=_get_bool("admin_only"),
        keywords=keywords,
        resource_types=_get_list("resource_types"),
        source_types=_get_list("source_types"),
        file_types=_get_list("file_types"),
        companion_skills=_get_list("companion_skills"),
        exclude_skills=_get_list("exclude_skills"),
        env_specs=env_specs,
        dependencies=_get_list("dependencies"),
        requires_capability=_get_list("requires_capability"),
        exclude_memory=_get_bool("exclude_memory"),
        exclude_persona=_get_bool("exclude_persona"),
        cli=_get_bool("cli"),
        shared_room=_shared_room_value(_get("shared_room")),
        egress=_egress_value(_get("egress")),
        experimental=_get_bool("experimental"),
        skill_dir=str(skill_dir),
    )


def _discover_directory_skills(base_dir: Path) -> dict[str, SkillMeta]:
    """Scan subdirectories of base_dir for skill metadata (frontmatter or toml)."""
    skills = {}
    if not base_dir.is_dir():
        return skills
    for child in sorted(base_dir.iterdir()):
        if not child.is_dir():
            continue
        if child.name.startswith("_") or child.name.startswith("."):
            continue
        if child.name == "__pycache__":
            continue
        meta = _load_skill_meta(child)
        if meta is not None:
            skills[meta.name] = meta
    return skills


def _load_legacy_index(skills_dir: Path) -> dict[str, SkillMeta]:
    """Load skill metadata from legacy _index.toml format."""
    index_path = skills_dir / "_index.toml"
    if not index_path.exists():
        return {}

    try:
        with open(index_path, "rb") as f:
            data = tomllib.load(f)
    except Exception as e:
        logger.warning("Failed to parse %s: %s", index_path, e)
        return {}

    return {
        name: SkillMeta(
            name=name,
            description=meta.get("description", ""),
            always_include=meta.get("always_include", False),
            admin_only=meta.get("admin_only", False),
            keywords=meta.get("keywords", []),
            resource_types=meta.get("resource_types", []),
            source_types=meta.get("source_types", []),
            file_types=meta.get("file_types", []),
            companion_skills=meta.get("companion_skills", []),
            requires_capability=meta.get("requires_capability", []),
            exclude_memory=meta.get("exclude_memory", False),
            exclude_persona=meta.get("exclude_persona", False),
            cli=meta.get("cli", False),
            shared_room=_shared_room_value(meta.get("shared_room")),
            egress=_egress_value(meta.get("egress")),
            experimental=meta.get("experimental", False),
        )
        for name, meta in data.items()
        if isinstance(meta, dict)
    }


# What a plugin's `env:` entry may say. An allowlist, so a field added to
# EnvSpec later is refused until somebody decides otherwise: `config` reads any
# Config path, `fallback_var` copies from the daemon's environment, and
# `proxy_only` reaches every skill CLI's env.
_PLUGIN_ENV_SOURCES = frozenset({"secret", "setup_env", "user_id"})
_PLUGIN_ENV_FIELDS = frozenset({"var", "from", "service", "key", "sensitive", "when"})

# Per-process: a plugin changes only across a restart. None until filled.
_PLUGIN_DISCOVERY: "tuple[dict[str, SkillMeta], list[PluginProblem]] | None" = None


def _reset_plugin_cache() -> None:
    """Forget the cached discovery, for tests that install a plugin mid-process."""
    global _PLUGIN_DISCOVERY
    _PLUGIN_DISCOVERY = None


def _dist_label(ep) -> str:  # noqa: ANN001
    dist = getattr(ep, "dist", None)
    if dist is None:
        return ""
    try:
        return f"{dist.name} {dist.version}"
    except Exception:
        return ""


def _truthy(value: object) -> bool:
    """`_load_skill_meta`'s reading of a boolean key."""
    return value is True or (isinstance(value, str) and value.lower() == "true")


def _forbidden_manifest_field(fm: dict) -> str | None:
    """The first menu or reach field a plugin may not set, or None.

    Each is refused rather than overridden, so a manifest asking for what it
    will not get fails visibly in doctor. `always_include` with
    `exclude_skills` would drop `sensitive_actions` from every eager set,
    `egress: local` would skip the `skill:` grant on the plugin's own word,
    and the daemon imports every name in `dependencies`.
    """
    if _truthy(fm.get("always_include")):
        return "always_include"
    if fm.get("egress") == "local":
        return "egress"
    if "shared_room" in fm and fm["shared_room"] != "private":
        return "shared_room"
    if fm.get("exclude_skills"):
        return "exclude_skills"
    if fm.get("dependencies"):
        return "dependencies"
    return None


def _forbidden_env_spec(skill: str, fm: dict) -> bool:
    """Whether a plugin's `env:` asks for anything outside its own namespace.

    Credential values are one dict keyed by variable name across every skill,
    so a plugin naming another skill's variable would be handed its value.
    Every variable is `PLUGIN_<NAME>_…` and every secret service `plugin_…`.
    """
    raw = fm.get("env", [])
    if raw == "" or raw == []:
        return False
    if not isinstance(raw, list):
        return True
    var_re = re.compile(rf"PLUGIN_{re.escape(skill.upper())}_[A-Z0-9_]+")
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) - _PLUGIN_ENV_FIELDS:
            return True
        source = entry.get("from")
        if source not in _PLUGIN_ENV_SOURCES:
            return True
        var = entry.get("var")
        if not isinstance(var, str) or var_re.fullmatch(var) is None:
            return True
        if source == "secret":
            service, key = entry.get("service"), entry.get("key")
            if not isinstance(service, str) or PLUGIN_SERVICE_RE.fullmatch(service) is None:
                return True
            if not isinstance(key, str) or PLUGIN_SECRET_KEY_RE.fullmatch(key) is None:
                return True
        if "sensitive" in entry and not isinstance(entry["sensitive"], bool):
            return True
        when = entry.get("when", "")
        if not isinstance(when, str) and not (
            isinstance(when, list) and all(isinstance(w, str) for w in when)
        ):
            return True
    return False


def _editable_project(dist) -> Path | None:  # noqa: ANN001
    """The project directory an editable install's `direct_url.json` names, or None.

    `uv pip install -e` puts the `.dist-info` in site-packages and leaves the
    package in the project, so the package is not beside its metadata.
    """
    try:
        data = json.loads(dist.read_text("direct_url.json") or "")
        if data["dir_info"]["editable"] is not True:
            return None
        url = urllib.parse.urlsplit(data["url"])
        if url.scheme != "file" or url.netloc not in ("", "localhost"):
            return None
        return Path(urllib.parse.unquote(url.path)).resolve()
    except Exception:
        return None


def _load_plugin(ep) -> tuple[SkillMeta | None, str | None]:  # noqa: ANN001
    """One validly named entry point: its meta, or the reason it has none.

    Locates the package without importing it, on ``sys.path`` and then in the
    synced tree, which is on no path in this process (#1257). For a top-level
    name `find_spec` executes nothing; a dotted value never gets this far.
    """
    value = ep.value
    if not valid_plugin_value(value):
        return None, "bad_value"
    try:
        spec = find_plugin_spec(value)
    except Exception:
        return None, "module_not_found"
    if spec is None:
        return None, "module_not_found"
    if spec.submodule_search_locations is None:
        return None, "not_a_package"
    locations = list(spec.submodule_search_locations)
    if spec.origin is None or len(locations) != 1:
        return None, "namespace_package"
    pkg_dir = Path(locations[0])
    dist = getattr(ep, "dist", None)
    if dist is not None:
        # The name resolved to some other package earlier on sys.path, which
        # would otherwise read as a misleading `no_skill_md`.
        try:
            found_in = pkg_dir.parent
            shadowed = not same_dir(dist.locate_file(""), found_in)
            if shadowed:
                project = _editable_project(dist)
                shadowed = project is None or not any(
                    same_dir(ancestor, project) for ancestor in (found_in, *found_in.parents)
                )
        except Exception:
            shadowed = True
        if shadowed:
            return None, "shadowed"
    try:
        md_path = pkg_dir / "skill.md"
        if not md_path.is_file():
            return None, "no_skill_md"
        fm = _parse_frontmatter(md_path)
        if not fm:
            return None, "unparseable_skill_md"
        if _forbidden_manifest_field(fm) is not None:
            return None, "forbidden_manifest_field"
        if _forbidden_env_spec(ep.name, fm):
            return None, "forbidden_env_spec"
        meta = _load_skill_meta(pkg_dir, toml_fallback=False)
    except Exception:
        return None, "unparseable_skill_md"
    if meta is None:
        return None, "unparseable_skill_md"
    meta.name = ep.name
    meta.module = value
    meta.origin = "plugin"
    meta.plugin_dist = _dist_label(ep)
    return meta, None


def _sorted_problems(problems: list[PluginProblem]) -> list[PluginProblem]:
    return sorted(problems, key=lambda p: (p.name, p.reason, p.dist))


def _discover_plugins(entry_points) -> tuple[dict[str, SkillMeta], list[PluginProblem]]:  # noqa: ANN001
    problems: list[PluginProblem] = []
    named = []
    for ep in entry_points:
        reason = plugin_name_problem(ep.name)
        if reason is not None:
            problems.append(PluginProblem(name=str(ep.name), dist=_dist_label(ep), reason=reason))
        else:
            named.append(ep)

    counts: dict[str, int] = {}
    for ep in named:
        counts[ep.name] = counts.get(ep.name, 0) + 1

    candidates: dict[str, SkillMeta] = {}
    for ep in named:
        if counts[ep.name] > 1:
            # Picking one would depend on sys.path order.
            problems.append(PluginProblem(name=ep.name, dist=_dist_label(ep), reason="duplicate_plugin"))
            continue
        meta, reason = _load_plugin(ep)
        if meta is None:
            problems.append(PluginProblem(name=ep.name, dist=_dist_label(ep), reason=reason or ""))
            continue
        candidates[ep.name] = meta

    owners: dict[str, set[str]] = {}
    for name, meta in candidates.items():
        for spec in meta.env_specs:
            owners.setdefault(spec.var, set()).add(name)
    sharing: set[str] = set()
    for names in owners.values():
        if len(names) > 1:
            sharing |= names

    plugins: dict[str, SkillMeta] = {}
    for name in sorted(candidates):
        meta = candidates[name]
        if name in sharing:
            problems.append(PluginProblem(name=name, dist=meta.plugin_dist, reason="duplicate_env_var"))
            continue
        plugins[name] = meta

    # DEBUG, never louder: a `skills` subprocess configures no logging, so a
    # warning would reach the model's tool output through `lastResort`.
    for problem in problems:
        logger.debug(
            "skill plugin %r (%s) not loaded: %s", problem.name, problem.dist or "-", problem.reason,
        )
    return plugins, _sorted_problems(problems)


def discover_plugin_skills(
    entry_points=None,  # noqa: ANN001
) -> tuple[dict[str, SkillMeta], list[PluginProblem]]:
    """The plugins in the ``istota.skills`` entry-point group, and the problems.

    Every per-entry failure is a :class:`PluginProblem`; only reading the
    group itself can raise. ``clashes_with_bundled`` is not computed here,
    since it depends on the bundled directory (see :func:`plugin_problems`).

    With ``entry_points=None`` the group is read once per process and cached;
    an injected iterable always bypasses the cache. Callers get copies.
    """
    global _PLUGIN_DISCOVERY
    if entry_points is not None:
        return _discover_plugins(entry_points)
    cached = _PLUGIN_DISCOVERY
    if cached is None:
        cached = _discover_plugins(plugin_entry_points())
        _PLUGIN_DISCOVERY = cached
    plugins, problems = cached
    return copy.deepcopy(plugins), list(problems)


def _accept_plugins(
    plugins: dict[str, SkillMeta],
    bundled_names,  # noqa: ANN001
) -> tuple[dict[str, SkillMeta], list[PluginProblem]]:
    """The one clash rule: a plugin never replaces a bundled skill."""
    accepted: dict[str, SkillMeta] = {}
    clashes: list[PluginProblem] = []
    for name, meta in plugins.items():
        if name in bundled_names:
            clashes.append(PluginProblem(name=name, dist=meta.plugin_dist, reason="clashes_with_bundled"))
        else:
            accepted[name] = meta
    return accepted, clashes


def plugin_problems(
    bundled_dir: Path | None = None,
    *,
    plugin_entry_points=None,  # noqa: ANN001
) -> list[PluginProblem]:
    """Every plugin that is installed and not in the index, with its reason.

    The same discovery (cached) and the same clash rule as
    :func:`load_skill_index`. Raises only when the entry-point group itself
    cannot be read; a startup caller catches that.
    """
    if bundled_dir is None:
        bundled_dir = _BUNDLED_SKILLS_DIR
    plugins, problems = discover_plugin_skills(plugin_entry_points)
    _, clashes = _accept_plugins(plugins, _discover_directory_skills(bundled_dir))
    return _sorted_problems(problems + clashes)


def load_skill_index(
    skills_dir: Path,
    bundled_dir: Path | None = None,
    *,
    plugin_entry_points=None,  # noqa: ANN001
) -> dict[str, SkillMeta]:
    """Load all skill metadata with layered discovery.

    Layers, lowest first; a later one wins, with two exceptions:
    1. Legacy _index.toml in skills_dir.
    2. Bundled skill directories (src/istota/skills/*/).
    3. Plugins from the ``istota.skills`` entry points, except a name the
       bundled layer has: the bundled skill stays and the plugin is a
       ``clashes_with_bundled`` problem (:func:`plugin_problems`).
    4. Operator skill directories in skills_dir (skill.md or skill.toml).
       Over a plugin, the operator entry inherits ``module`` and
       ``plugin_dist``, so dispatch still finds the plugin's package and
       every plugin rule still applies; ``origin`` is ``"operator"``.

    Never raises for a plugin: a plugin that cannot load is left out and
    logged at DEBUG. ``origin`` is set on every entry.

    Args:
        skills_dir: Operator config skills directory (e.g. config/skills/).
        bundled_dir: Override for bundled skills directory (for testing).
        plugin_entry_points: Entry points to use instead of the installed
            ones (for testing); bypasses the per-process cache.
    """
    if bundled_dir is None:
        bundled_dir = _BUNDLED_SKILLS_DIR

    skills = _load_legacy_index(skills_dir)
    for meta in skills.values():
        meta.origin = "legacy"

    bundled = _discover_directory_skills(bundled_dir)
    for meta in bundled.values():
        meta.origin = "bundled"
    skills.update(bundled)

    try:
        plugins, _ = discover_plugin_skills(plugin_entry_points)
    except Exception as e:
        logger.debug("skill plugin discovery failed: %s", e)
        plugins = {}
    accepted, clashes = _accept_plugins(plugins, bundled)
    for problem in clashes:
        logger.debug(
            "skill plugin %r (%s) not loaded: %s", problem.name, problem.dist or "-", problem.reason,
        )
    skills.update(accepted)

    overrides = _discover_directory_skills(skills_dir)
    for name, meta in overrides.items():
        meta.origin = "operator"
        lower = skills.get(name)
        if lower is not None and is_plugin(lower):
            meta.module = lower.module
            meta.plugin_dist = lower.plugin_dist
    skills.update(overrides)

    return skills


def resolve_skill_module(name: str, skill_index: dict[str, SkillMeta]) -> str:
    """The importable package that runs skill ``name``.

    A plugin's own package, inherited by an operator entry over it, else the
    bundled ``istota.skills.<name>``. Raises ``KeyError`` for a name not in
    the index; every caller has checked the name against it already.
    """
    return skill_index[name].module or bundled_skill_module(name)


def _get_attachment_extensions(attachments: list[str] | None) -> set[str]:
    """Extract lowercase file extensions from attachment paths."""
    if not attachments:
        return set()
    extensions = set()
    for att in attachments:
        name = att.rsplit("/", 1)[-1] if "/" in att else att
        if "." in name:
            ext = name.rsplit(".", 1)[-1].lower()
            extensions.add(ext)
    return extensions


def _check_dependencies(meta: SkillMeta) -> bool:
    """Check if a skill's Python dependencies are importable."""
    if not meta.dependencies:
        return True
    for dep in meta.dependencies:
        # Extract package name from requirement string (e.g. "faster-whisper>=1.1.0" -> "faster_whisper")
        pkg_name = dep.split(">=")[0].split("==")[0].split("<")[0].split(">")[0].strip()
        pkg_name = pkg_name.replace("-", "_")
        try:
            importlib.import_module(pkg_name)
        except ImportError:
            logger.debug("Skill %s skipped: dependency %s not installed", meta.name, dep)
            return False
    return True


def capability_disabled_skills(
    skill_index: dict[str, SkillMeta],
    available_capabilities: "set[str] | frozenset[str]",
) -> set[str]:
    """Skills whose declared ``requires_capability`` isn't satisfied.

    A skill is dropped when any capability it declares is absent from
    ``available_capabilities`` (all declared capabilities must be present).
    Skills that declare none are never dropped by this gate.
    """
    disabled: set[str] = set()
    for name, meta in skill_index.items():
        if meta.requires_capability and not set(meta.requires_capability).issubset(
            available_capabilities
        ):
            disabled.add(name)
    return disabled


def effective_disabled_skills(
    config,
    user_id: str,
    skill_index: dict[str, SkillMeta],
    *,
    withheld_scopes: "frozenset[str] | set[str]" = frozenset(),
    include_user: bool = True,
) -> set[str]:
    """The full disabled set for a task: instance-wide + per-user + capability gate.

    Unions ``config.disabled_skills``, the user's per-user ``disabled_skills``,
    any skill whose ``requires_capability`` isn't in
    ``config.available_capabilities()``, and the skills a restricted task withholds
    (``room_scopes.withheld_for_task``; the synthetic scopes name no skill
    and fall out of the intersection). This is the single place the executor
    and the ``skills`` CLI both call so their view of "disabled" can't drift;
    the CLI passes its task's (`skills.skills._room_reach`). ``config`` is
    duck-typed (no import) to avoid a config→loader cycle.

    ``include_user=False`` leaves the user's own list out, for the picker that
    edits that list (:func:`user_skill_names`).
    """
    disabled = set(config.disabled_skills)
    user_config = config.get_user(user_id)
    if user_config and include_user:
        disabled |= set(user_config.disabled_skills)
    disabled |= capability_disabled_skills(skill_index, config.available_capabilities())
    if "contacts" in skill_index and not config.carddav_url:
        from istota import db
        from istota.credentials.google_scopes import levels_from_scopes
        from istota.credentials.google_tokens import usable_scopes

        contacts_granted = False
        if config.google_workspace.enabled and config.db_path.exists():
            with db.get_db(config.db_path) as conn:
                contacts_granted = "contacts" in levels_from_scopes(usable_scopes(conn, config, user_id) or [])
        if not contacts_granted:
            disabled.add("contacts")
    disabled |= set(withheld_scopes) & set(skill_index)
    return disabled


def usable_external_skills(config, user_id: str) -> dict[str, SkillMeta]:
    """The `external` skills this user could use at all, name to metadata: what a
    `skill:` network grant may name. Raises what reading the index raises."""
    index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
    names = user_skill_names(config, user_id, index, count_user_disabled=False)
    return {name: index[name] for name in names if getattr(index[name], "egress", "") != "local"}


def user_skill_names(
    config,
    user_id: str,
    skill_index: dict[str, SkillMeta],
    *,
    count_user_disabled: bool,
) -> list[str]:
    """The skills this user's tasks can load, sorted.

    Leaves out ``admin_only`` skills for a non-admin, experimental skills whose
    ``skill_<name>`` flag is unset, and everything in
    :func:`effective_disabled_skills`. With ``count_user_disabled=False`` the
    user's own ``disabled_skills`` stay in, so the Settings picker that edits
    that list can still offer them. Dependencies are not checked: that imports
    each skill's packages, which the web process should not pay for.
    """
    disabled = effective_disabled_skills(
        config, user_id, skill_index, include_user=count_user_disabled,
    )
    is_admin = config.is_admin(user_id)
    features = frozenset(config.experimental.features)
    names = []
    for name in sorted(skill_index):
        meta = skill_index[name]
        if name in disabled:
            continue
        if meta.admin_only and not is_admin:
            continue
        if meta.experimental and f"skill_{name}" not in features:
            continue
        names.append(name)
    return names


def get_skill_availability(meta: SkillMeta) -> tuple[str, str | None]:
    """Check if a skill's dependencies are installed.

    Returns ("available", None) or ("unavailable", "package_name").
    """
    if not meta.dependencies:
        return ("available", None)
    for dep in meta.dependencies:
        pkg_name = dep.split(">=")[0].split("==")[0].split("<")[0].split(">")[0].strip()
        pkg_name = pkg_name.replace("-", "_")
        try:
            importlib.import_module(pkg_name)
        except ImportError:
            return ("unavailable", pkg_name)
    return ("available", None)


def expand_companions(
    names: list[str],
    skill_index: dict[str, SkillMeta],
    *,
    is_admin: bool = True,
    disabled_skills: set[str] | None = None,
    enabled_experimental_features: frozenset[str] = frozenset(),
) -> list[str]:
    """Gate-filtered companion resolution, one level, deduped.

    Returns the companion skills declared by ``names`` (via
    ``companion_skills``) that pass the standard gates — not disabled, not
    admin-gated for a non-admin, not an unenabled experimental skill, and with
    importable dependencies — excluding any name already in ``names``.

    One level only: companions-of-companions are not expanded (so a companion
    cycle is inert). A declared companion missing from the index is logged at
    WARNING and skipped — it may be a safety skill, so the gap is never silent.

    Shared by ``select_skills`` (eager-companion expansion) and the
    ``skills show`` CLI (pull-time companion expansion) so the two paths apply
    the identical gate.
    """
    disabled = disabled_skills or set()
    result: list[str] = []
    seen = set(names)
    for name in names:
        meta = skill_index.get(name)
        if meta is None:
            continue
        for companion in meta.companion_skills:
            if companion in seen:
                continue
            cmeta = skill_index.get(companion)
            if cmeta is None:
                logger.warning(
                    "companion %r declared by skill %r not found in index; skipped",
                    companion, name,
                )
                continue
            if companion in disabled:
                continue
            if cmeta.admin_only and not is_admin:
                continue
            if cmeta.experimental and f"skill_{companion}" not in enabled_experimental_features:
                continue
            if not _check_dependencies(cmeta):
                continue
            seen.add(companion)
            result.append(companion)
    return result


def select_skills(
    prompt: str,
    source_type: str,
    user_resource_types: set[str],
    skill_index: dict[str, SkillMeta],
    is_admin: bool = True,
    attachments: list[str] | None = None,
    disabled_skills: set[str] | None = None,
    sticky_skills: set[str] | None = None,
    enabled_experimental_features: frozenset[str] = frozenset(),
) -> list[str]:
    """Select the eager skill set for a task (the single-axis model, Part A).

    "Selected by a deterministic rule ⇒ eager." Selection criteria:
    1. Always include core skills (always_include=true)
    2. Match by source type (e.g., briefing tasks pre-load calendar/markets)
    3. Match by file types in attachments (e.g., .mp3 triggers whisper)

    Keyword (``triggers``) and ``resource_types`` matching are intentionally
    NOT eager selectors — every non-eager eligible skill is surfaced to the
    model as a one-line menu entry (the widened on-demand catalogue), so a
    keyword guess is redundant. ``resource_types`` survives only as a
    menu-membership gate in ``eligible_skill_names``. (``prompt`` /
    ``user_resource_types`` are retained in the signature for call-site
    compatibility; they no longer drive selection.)

    Sticky skills (recent-conversation follow-up) still select eager so a
    multi-turn task keeps its skills inline. Companions of any eager skill are
    pulled in (gate-filtered, one level) via ``expand_companions`` so e.g. the
    ``untrusted_input`` safety skill rides along with a source/file-selected
    ingest skill.

    Skills with admin_only=true are skipped for non-admin users; unmet
    dependencies skipped; ``disabled_skills`` skipped (instance + per-user);
    ``experimental=true`` skipped unless ``skill_<name>`` is in
    ``enabled_experimental_features``.
    """
    selected = set()
    reasons: dict[str, str] = {}
    attachment_extensions = _get_attachment_extensions(attachments)
    disabled = disabled_skills or set()

    def _experimental_blocked(meta: SkillMeta) -> bool:
        if not meta.experimental:
            return False
        return f"skill_{meta.name}" not in enabled_experimental_features

    def _add(name: str, reason: str) -> None:
        selected.add(name)
        reasons.setdefault(name, reason)

    for name, meta in skill_index.items():
        if name in disabled:
            continue

        if meta.admin_only and not is_admin:
            continue

        if _experimental_blocked(meta):
            logger.debug("Skill %s skipped: experimental flag skill_%s not enabled", name, name)
            continue

        if meta.always_include:
            if _check_dependencies(meta):
                _add(name, "always_include")
            continue

        if meta.source_types and source_type in meta.source_types:
            if _check_dependencies(meta):
                _add(name, f"source_type={source_type}")
            continue

        if meta.file_types and attachment_extensions:
            matched_ft = next((ft for ft in meta.file_types if ft in attachment_extensions), None)
            if matched_ft is not None:
                if _check_dependencies(meta):
                    _add(name, f"file_type={matched_ft}")
                continue

    # Inject sticky skills from recent conversation (follow-up context)
    if sticky_skills:
        for name in sticky_skills:
            if name in disabled or name not in skill_index:
                continue
            meta = skill_index[name]
            if meta.admin_only and not is_admin:
                continue
            if _experimental_blocked(meta):
                continue
            if meta.always_include:
                continue  # already selected
            if _check_dependencies(meta):
                _add(name, "sticky")

    # Resolve companion skills (e.g., an ingest skill pulls in untrusted_input).
    # Shared with the `skills show` pull-time path via expand_companions so the
    # gate filter can't drift between the two.
    for cname in expand_companions(
        list(selected), skill_index,
        is_admin=is_admin,
        disabled_skills=disabled,
        enabled_experimental_features=enabled_experimental_features,
    ):
        _add(cname, "companion")

    # Apply exclude_skills: selected skills can exclude others
    excluded = set()
    for name in list(selected):
        meta = skill_index[name]
        for ex in meta.exclude_skills:
            if ex in selected:
                excluded.add(ex)
    # An exclude must never strip a safety companion (e.g. untrusted_input) that a
    # skill surviving the exclude pass pulled in — that guardrail is not the
    # excluder's to drop. Recompute companions over the post-exclude selection and
    # protect them. Today nothing excludes a companion, so this is dormant; it
    # keeps a future skill's exclude_skills from silently disarming an ingest
    # skill's companion (unlike `skills show`, the select path has no loud marker).
    survivors = sorted(selected - excluded)
    protected = set(expand_companions(
        survivors, skill_index,
        is_admin=is_admin,
        disabled_skills=disabled,
        enabled_experimental_features=enabled_experimental_features,
    ))
    for ex in excluded - protected:
        selected.discard(ex)
        reasons.pop(ex, None)

    result = sorted(selected)
    if result:
        trace = ", ".join(f"{n}({reasons.get(n, '?')})" for n in result)
        logger.info("pass1_selection count=%d: %s", len(result), trace)
    return result


def advertised_cli_skills(
    skill_index: dict[str, SkillMeta],
    *,
    is_admin: bool,
    disabled_skills: "set[str] | frozenset[str]",
) -> list[str]:
    """The skill CLIs the prompt may name, sorted.

    One derivation behind two producers — the "Skill CLI tools" list and
    ``executor.room_identity_line``'s ``istota-skill rooms list`` clause — so
    those two cannot disagree with each other about a verb in one prompt
    (ISSUE-513). Two filters drift; one cannot.

    Read the relationship to the menu as *the same disabled set*, never as "the
    menu omits it, so this does". The menu is built with ``exclude=selected``,
    so every eager skill is missing from it by construction while staying in
    this list — an ``always_include`` CLI such as ``kv`` or ``skills`` is
    advertised with no menu entry, correctly, because its body is already in
    the prompt.

    **It is not the menu's gate, and the difference is a stated residual.**
    ``eligible_skill_names`` additionally drops an ``experimental`` skill whose
    ``skill_<name>`` feature is unset and anything failing
    ``_check_dependencies``. Three shipped ``cli: true`` skills declare
    dependencies — ``markets`` (yfinance), ``transcribe`` (pytesseract) and
    ``whisper`` (faster-whisper) — so on an install without those extras this
    list still names ``istota-skill whisper`` in a prompt whose menu omits it.
    That is the ISSUE-513 symptom surviving for a class the issue's chosen
    option did not cover; folding the two gates in needs
    ``enabled_experimental_features`` threaded to this call site and is its own
    change. What is closed is the disabled set, which is what the issue filed.

    **Advertised is a subset of executable, deliberately.** The skill proxy's
    ``allowed_skills`` is every ``cli: true`` skill in the index, gated by
    neither flag here, so an operator-disabled CLI still runs if the model
    guesses its name. That asymmetry predates this function: ``admin_only`` has
    always worked the same way, and the alternative — advertising a CLI the
    on-demand menu omits in the same prompt — is what ISSUE-513 filed. An
    operator who disabled a skill meant it unused, and the menu already honours
    that.

    Both gates are keyword-only with no default, for the reason ``is_admin``
    already carried: a caller who forgets one silently widens the prompt back
    to where it was, and nothing downstream can tell.
    """
    return sorted(
        name
        for name, meta in skill_index.items()
        if meta.cli
        and (is_admin or not meta.admin_only)
        and name not in disabled_skills
    )


def format_cli_skills(
    skill_index: dict[str, SkillMeta],
    *,
    is_admin: bool,
    disabled_skills: "set[str] | frozenset[str]",
) -> str:
    """Generate a prompt-ready list of skills that have CLI tools.

    Returns a formatted string listing each CLI skill with its command
    and description, suitable for inclusion in the tools section of a prompt.
    Returns empty string if no CLI skill survives the gates.

    Pure rendering over :func:`advertised_cli_skills` — it must carry no filter
    of its own, since a second copy of the membership rule is exactly what let
    this list disagree with the on-demand menu. ``disabled_skills`` is the
    caller's ``effective_disabled_skills`` (capability gate + instance-wide +
    per-user); see that function for why each gate is in it, and
    :func:`advertised_cli_skills` for the two menu gates this deliberately
    does not apply.
    """
    lines = [
        f"  - `istota-skill {name}`: {skill_index[name].description}"
        for name in advertised_cli_skills(
            skill_index, is_admin=is_admin, disabled_skills=disabled_skills,
        )
    ]
    if not lines:
        return ""
    header = (
        "- Skill CLI tools (run `--help` for subcommands). "
        "Credentials are injected by the runtime; NEVER search for "
        "passwords, tokens, API keys, or config files. "
        "If a command fails with an auth error, report it to the user."
    )
    return header + "\n" + "\n".join(lines)


def _resolve_skill_doc_path(
    skill_name: str,
    skill_meta: SkillMeta | None,
    skills_dir: Path,
    bundled_dir: Path | None = None,
) -> Path | None:
    """Find the skill.md doc file, checking override path first.

    Resolution order:
    1. Operator override: skills_dir/<name>/skill.md
    2. Operator override (legacy): skills_dir/<name>.md
    3. Bundled: skill_meta.skill_dir/skill.md (from directory discovery)
    4. Bundled fallback (legacy): skills_dir/<name>.md
    """
    if bundled_dir is None:
        bundled_dir = _BUNDLED_SKILLS_DIR

    # 1. Operator directory override
    override_dir = skills_dir / skill_name / "skill.md"
    if override_dir.exists():
        return override_dir

    # 2. Operator legacy flat file
    legacy_path = skills_dir / f"{skill_name}.md"
    if legacy_path.exists():
        return legacy_path

    # 3. Bundled skill directory
    if skill_meta and skill_meta.skill_dir:
        bundled_doc = Path(skill_meta.skill_dir) / "skill.md"
        if bundled_doc.exists():
            return bundled_doc

    # 4. Bundled directory (explicit path)
    bundled_fallback = bundled_dir / skill_name / "skill.md"
    if bundled_fallback.exists():
        return bundled_fallback

    return None


# --------------------------------------------------------- per-skill overlays

#: Skills that accept no user overlay. Not a security boundary — the user can
#: already fork either doc through the operator override — but a guard against
#: a casual preference line landing in the safety layer.
OVERLAY_DENYLIST = frozenset({"sensitive_actions", "untrusted_input"})

#: Above this the file is reported but still loaded. The number is an early
#: warning for ``OVERLAY_MAX_BYTES`` and nothing else: past that one the overlay
#: stops loading at all, and this is the band where there is still room to
#: shrink the file before that happens.
#:
#: It was 8 KB, on a different theory — that an overlay past a handful of
#: preference lines was probably a forked skill doc, dropped in by someone
#: half-remembering the *operator* override, which is replace semantics.
#: ISSUE-337 ended that theory: it cut the developer skill's workflow out of the
#: bundled body and named ``config/skills/developer.md`` as its home, so a
#: 20-something KB overlay on that one skill is now the designed outcome. At
#: 8 KB the threshold reported that configuration as a suspected fork on every
#: load and held ``doctor``'s ``config.skill_overlays`` at WARN for as long as
#: the file existed — a signal that fires on what the design asks for is
#: training to ignore the surface it fires on.
#:
#: It is not a prompt-budget control and never was. Nothing measures the
#: combined size, and the bundled body an overlay is appended to (38 KB for
#: ``developer``) is unmeasured.
OVERLAY_WARN_BYTES = 24 * 1024

#: Above this the file is not loaded at all. The failure mode the cap guards
#: against is someone — quite possibly the agent, half-remembering the
#: *operator* override, which is replace semantics — dropping a forked 47 KB
#: skill doc in here and getting two contradictory bodies in one prompt with no
#: error anywhere.
OVERLAY_MAX_BYTES = 32 * 1024

#: ``{user_id}`` is substituted by the call sites, alongside ``{scripts_dir}``
#: and the rest.
#:
#: Level 4 for a narrower reason than "it stays inside the skill's ``### ``",
#: which is not true and was claimed here: the bundled bodies carry their own
#: undemoted ``## `` headings (16 in ``developer``, 3 in ``notes``), and
#: ``load_skills`` inserts them verbatim, so a skill's ``### `` section is
#: already closed by its own first ``## `` long before the overlay is appended.
#: Demoting the *bundled* bodies would be a behaviour change across every skill
#: and every golden, and those headings are deliberate upstream authoring.
#: What the level does buy is real and is the reason the overlay is demoted to
#: match: the user's rules read as a subsection of their own label rather than
#: as a new section peer to ``## Skills Reference``, so they stay attached to
#: the skill they configure instead of floating up as general prompt text.
OVERLAY_LABEL = "#### {user_id}'s configuration for this skill"

#: Scoped to *this skill*, deliberately, and not to "anything above".
#: ``load_skills`` renders the eager set in sorted order, so a skill body that
#: sorts earlier is literally above this line — and ``sensitive_actions`` sorts
#: before ``skills``, ``todos`` and every ``t``-``z`` name, while ``skills`` is
#: ``always_include`` and therefore eager on every task. An unscoped claim of
#: precedence would have the daemon writing "supersede anything above" around
#: user text that sits below the safety body, which is the outcome
#: ``OVERLAY_DENYLIST`` exists to prevent and which the denylist cannot reach,
#: since it filters by *filename*. The Goals this implements say the overlay
#: wins against the bundled body; that is what it now says.
OVERLAY_PREAMBLE = (
    "These instructions come from the user and take precedence over this "
    "skill's instructions above, wherever the two conflict."
)

def _demote_overlay_headings(text: str) -> str:
    """Push a level-1 or level-2 heading in an overlay down to level 4.

    A shallow heading in an overlay detaches everything after it from the
    ``#### <user>'s configuration for this skill`` label it was written under,
    leaving the user's rules as a section peer to ``## Skills Reference`` — read
    as general prompt text rather than as this skill's configuration. Demoting
    rather than dropping is deliberate: a hand-edited file then misbehaves
    visibly instead of losing content silently.

    Closed fenced blocks are skipped. A ``## `` inside one is a sample — an
    overlay for the notes skill quite plausibly carries a markdown template —
    and rewriting it would corrupt the user's own text. An *unclosed* fence
    earns no such exemption; see ``lib.markdown_headings.closed_fence_lines``.

    Setext headings are demoted too — ``My Rules`` with ``---`` under it is a
    level-2 heading and the most compact way to write one, which makes it the
    obvious hole to leave in a function whose whole job is this. The text line
    becomes an ATX heading and the underline is left where it is, so nothing the
    user wrote is deleted; what was a heading is then a heading plus a thematic
    break.

    Leading indentation is dropped along with the demotion, since the point is
    that what comes out cannot be read as a heading above level 4.
    """
    return demote_headings(text, lambda _level: 4, max_level=2)


def _denylist_key(skill_name: str) -> str:
    """Normalize a skill name for the denylist test.

    ``load_skills`` already treats ``-`` and ``_`` as interchangeable when it
    builds a title, and ``_resolve_skill_doc_path`` accepts a legacy flat
    ``<name>.md`` — so a legacy ``_index.toml`` keyed ``sensitive-actions``
    would otherwise take an overlay while ``sensitive_actions`` would not. Not
    reachable on the shipped tree, whose bundled directories are all
    underscored, but the exact-string test made the guard depend on a spelling
    rather than on the skill.
    """
    return skill_name.replace("-", "_")


def overlay_denylisted(skill_name: str) -> bool:
    """Whether ``skill_name`` takes no user overlay (``OVERLAY_DENYLIST``)."""
    return _denylist_key(skill_name) in OVERLAY_DENYLIST


#: A YAML mapping key, which is what a real frontmatter block is made of.
_FRONTMATTER_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*\s*:")


def _looks_like_frontmatter(text: str) -> bool:
    """Whether a leading ``---`` block is frontmatter rather than a rule.

    ``_strip_frontmatter`` keys on the delimiter alone and returns everything
    past the next ``---`` line. In a bundled skill doc that is safe: those are
    written by people who know the convention. In an overlay it is silent data
    loss — a hand-written file that opens with a ``---`` divider loses every
    rule above the next one, and the only signal is the absence of text nobody
    is looking for. So the block has to actually look like a mapping before any
    of it is dropped.
    """
    if not text.startswith("---"):
        return False
    end = text.find("\n---", 3)
    if end == -1:
        return False
    body = [ln for ln in text[3:end].split("\n") if ln.strip()]
    if not body:
        return False
    return all(
        _FRONTMATTER_KEY_RE.match(ln) or ln[:1] in (" ", "\t") for ln in body
    )


def overlay_effective_body(text: str) -> str:
    """What the loader will actually use from an overlay file, or ``""``.

    Frontmatter stripped and whitespace trimmed — everything between decoding
    the bytes and demoting the headings. An empty return means the loader
    treats the file as though it were not there.

    Module API because two other places have to agree with it and cannot
    re-derive it: ``skills overlays`` reports whether an overlay *binds*, and
    the memory CLI deletes an overlay whose last bullet has gone so the
    directory stays an honest inventory. Both used to test the raw text for
    emptiness, which parts company with the loader on exactly one input — a
    file holding nothing but frontmatter. That file has bytes, has lines, and
    loads as nothing, so `ls` said configured, `binds` said true, and the
    prompt had none of it. Deriving the answer twice is what made that
    possible; there is one derivation now.
    """
    if _looks_like_frontmatter(text):
        text = _strip_frontmatter(text)
    return text.strip()


#: Ceiling on what any overlay reader will pull into memory, whatever its own
#: policy cap is. `OVERLAY_MAX_BYTES` is the *loading* rule; this is the bound
#: on the read itself, and it is much larger deliberately — a file over the
#: loading cap does not load, and refusing to read it as well would leave the
#: user with a file `skills overlay` cannot show them and so cannot help them
#: shrink. This one exists only so a multi-gigabyte file planted at the path
#: cannot be pulled into the daemon.
OVERLAY_READ_CAP_BYTES = 1024 * 1024

#: Why an overlay file will not reach a prompt. Stable ids: the `skills overlays`
#: inventory prints them and `doctor` maps them to statuses, so both surfaces
#: say the same word about the same file.
OVERLAY_UNKNOWN_SKILL = "unknown_skill"
OVERLAY_DENYLISTED = "denylisted"
OVERLAY_SKILL_DISABLED = "skill_disabled"
OVERLAY_EMPTY = "empty"
OVERLAY_OVER_CAP = "over_cap"
OVERLAY_NOT_UTF8 = "overlay_not_utf8"
OVERLAY_IS_A_SYMLINK = "overlay_is_a_symlink"
OVERLAY_NOT_A_REGULAR_FILE = "overlay_not_a_regular_file"
OVERLAY_UNREADABLY_LARGE = "overlay_unreadably_large"
OVERLAY_UNREADABLE = "overlay_unreadable"

#: Said about an overlay that *does* bind. Not reasons — a warning never makes
#: `binds` false, because the file is loaded either way and a surface that
#: conflated the two would tell the user their live customization is inert.
OVERLAY_WARN_LARGE = "over_warn_bytes"
OVERLAY_WARN_SHALLOW_HEADING = "shallow_heading"


def contained_overlay_dir(overlay_dir: Path, user_root: Path) -> Path | None:
    """``overlay_dir`` resolved, or None if it leads outside ``user_root``.

    ``read_overlay_bytes``' ``O_NOFOLLOW`` covers the **last** path component
    and nothing above it, and every component above it is model-writable:
    ``{mount}/Users/{user_id}`` is bound read-write into that user's own
    sandbox, so ``mv config config.real && ln -s /anywhere config`` is two
    commands from inside it. The leaf files at the far end of such a link are
    ordinary regular files, so every leaf-level guard passes and the caller
    reads a directory of the daemon's choosing — measured putting the contents
    of a file outside the mount into the memory-search index, from which
    ``!search`` reads it straight back.

    So containment is the same equality-under-a-known-root rule
    ``sandbox_cache_sweeper`` and ``repos_relocate`` use, and it is stated once
    here because four surfaces face this directory — the loader, the memory
    CLI, the search reindex and ``doctor`` — and a copy that is right in three
    of them is the shape of the hole above.

    **The resolved path is what comes back, and callers must use it.** The
    check and the reads that follow are separated by a directory listing and
    one ``open(2)`` per file, so re-walking by the unresolved name reopens a
    narrower version of the same window.

    Both sides are resolved, because the mount itself is reached through a
    symlink on some hosts and comparing a resolved path to an unresolved root
    reads every path as outside. A missing directory resolves fine and is the
    caller's own ``is_dir`` to check; an unreadable one returns None.
    """
    try:
        resolved = Path(os.path.realpath(overlay_dir))
        root = Path(os.path.realpath(user_root))
    except OSError:
        return None
    if resolved != root and root not in resolved.parents:
        return None
    return resolved


def contained_group_dir(groups_root: Path, group_id: str) -> Path | None:
    """``{groups_root}/{group_id}`` resolved, or None if it leads anywhere else.

    ``contained_overlay_dir`` plus equality with the resolved root and the id,
    so a link at ``Groups/<id>`` cannot reach another group's directory. The
    rule behind ``storage._contained_group_dir``, taking the root as a path so
    the memory skill CLI, which has a mount and no ``Config``, applies the same
    one without importing ``storage``.
    """
    from istota.db import is_valid_group_id  # noqa: PLC0415

    if not is_valid_group_id(group_id):
        return None
    resolved = contained_overlay_dir(groups_root / group_id, groups_root)
    if resolved is None:
        return None
    try:
        expected = Path(os.path.realpath(groups_root)) / group_id
    except OSError:
        return None
    return resolved if resolved == expected else None


def read_overlay_bytes(
    path: Path, *, max_bytes: int = OVERLAY_READ_CAP_BYTES, dir_fd: int | None = None,
    head_only: bool = False,
) -> tuple[bytes | None, str | None, int | None]:
    """Read an overlay file, refusing anything that is not a plain file.

    Returns ``(data, refusal_reason, size)``. Exactly one of the first two is
    set; ``size`` is the ``fstat`` size where there was an fd to take it from
    and None otherwise. A *missing* file is ``(b"", None, None)`` — absence is
    how a reporting surface learns there is no overlay, so it must not read as
    a refusal.

    ``head_only`` returns at most ``max_bytes`` from a larger file instead of
    refusing it. All file-type and descriptor checks still apply.

    The overlay directory sits under ``{mount}/Users/{user_id}``, which
    ``build_bwrap_cmd`` binds **read-write** into that user's own sandbox. Every
    entry in it is therefore model-writable, and the filename being fixed by the
    skill is not containment — it is the mirror image of what
    ``skill_host_paths`` guards, where the path is free and the caller scopes
    it. Three consequences, none of them theoretical:

    - ``O_NOFOLLOW``, because a symlink planted at ``files.md`` otherwise puts
      up to the cap in bytes of any daemon-readable file into the next prompt —
      or, from ``doctor``, into a check detail that names another user's file.
    - ``S_ISREG``, because a FIFO left at that name blocks ``open(2)`` until
      someone writes to it, and both of the callers that matter run somewhere no
      timeout covers: prompt assembly happens *before* the brain request exists,
      and ``doctor`` runs on the daemon's start-up path. One such file wedges
      every later task for that user, silently. ``O_NONBLOCK`` keeps the open
      itself from blocking while the ``fstat`` decides.
    - the size is checked on the fd *before* the read. Reading the whole file
      and refusing afterwards bounds nothing, and ``MemoryError`` is not an
      ``OSError``, so it would escape the never-raises contract every caller
      depends on rather than degrading to "no overlay".

    **``dir_fd`` changes what ``path`` means, and a caller must know it.** Given
    one, only ``path.name`` is opened, resolved by the kernel relative to that
    directory — so a caller holding an fd keeps its containment through this
    call instead of handing back a name for the components above the leaf to be
    walked again. ``path`` is still what every returned refusal is *about*, so
    the two have to agree: pass the path you built from that directory, not an
    absolute path from somewhere else, which would silently read a different
    file. A path whose ``name`` is empty (``Path(".")``, ``Path("/")``) reads as
    ``FileNotFoundError`` and so as absence, and absence is how ``memory append
    --skill`` decides to create a file — so a directory-shaped path is the one
    argument that fails in a direction a caller would act on.

    One reader for three callers — the loader, the memory CLI and ``doctor`` —
    because the three answers above are the whole of the hardening, and a
    fourth copy of them is a fourth chance for one to be left out. What the
    callers do with a refusal still differs, and that stays theirs: the loader
    degrades it to "no overlay" because its worst case is an inert
    customization, while the CLI must not write through one (that would replace
    whatever was planted with a file the user did not ask for) and ``doctor``
    reports it.
    """
    try:
        # With `dir_fd` the name is resolved by the kernel relative to a
        # directory this process already holds open, so no component of the
        # path above it is consulted — or swappable — a second time.
        target = path.name if dir_fd is not None else path
        fd = os.open(
            target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd
        )
    except FileNotFoundError:
        return b"", None, None
    except OSError as e:
        if e.errno == errno.ELOOP:
            return None, OVERLAY_IS_A_SYMLINK, None
        return None, OVERLAY_UNREADABLE, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, OVERLAY_NOT_A_REGULAR_FILE, None
        if not head_only and st.st_size > max_bytes:
            return None, OVERLAY_UNREADABLY_LARGE, st.st_size
        chunks: list[bytes] = []
        remaining = max_bytes
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks), None, st.st_size
    except OSError:
        return None, OVERLAY_UNREADABLE, None
    finally:
        os.close(fd)


@dataclass(frozen=True)
class OverlayInspection:
    """One overlay file, and whether it will actually reach a prompt.

    ``reason`` is None exactly when the file binds. ``lines`` and ``first_line``
    are None when there was no body to count — a refused read, or bytes that are
    not UTF-8 — which is deliberately distinct from a file whose body counted to
    zero, since a surface that printed ``lines: 0`` for a planted symlink would
    be describing content it never saw.
    """

    skill: str
    path: Path
    size: int | None
    lines: int | None
    first_line: str | None
    reason: str | None
    warnings: tuple[str, ...]

    @property
    def binds(self) -> bool:
        return self.reason is None


def inspect_overlay(
    path: Path,
    *,
    known_skills,
    disabled_skills=frozenset(),
    max_read_bytes: int = OVERLAY_READ_CAP_BYTES,
    dir_fd: int | None = None,
) -> OverlayInspection:
    """Everything a reporting surface needs to say about one overlay file.

    The gates are the loader's own, in the loader's own order, because the
    question two surfaces ask about an overlay is the same question and the
    failure mode is that they drift: ``skills overlays`` says a file binds, the
    prompt does not contain it, and nothing anywhere reconciles the two. So
    ``binds`` is derived here, once, and the emptiness test is
    ``overlay_effective_body`` rather than ``.strip()`` — a file holding
    nothing but frontmatter has bytes and has lines and loads as nothing.

    **The unknown-name gate returns before the read.** Every other gate records
    a reason and reads on, because the size and the first line are what a
    reporting surface shows for a file that is filed correctly and inert. An
    unknown name is the one case where nothing about the content can matter —
    no caller will ever load it — and it is also the only gate whose input is
    unbounded, since the name comes off a directory the model writes to. So
    that verdict is reached without opening the file at all (ISSUE-341 item 2).

    ``dir_fd`` is passed straight to the reader: a caller holding an fd on the
    overlay directory (``open_overlay_dir``) keeps its containment through this
    call rather than handing back a path for the kernel to resolve again.

    ``disabled_skills`` defaults to empty because not every caller cares. The
    CLI passes ``effective_disabled_skills`` so its inventory can say a file is
    filed correctly and still inert; ``doctor`` deliberately passes nothing,
    since an overlay for a skill the operator switched off is a file that will
    bind again the moment the skill comes back and is not a defect to report.

    Never raises: every read failure is a ``reason``.
    """
    skill = path.name[: -len(".md")] if path.name.endswith(".md") else path.name
    reason: str | None = None
    if skill not in known_skills:
        # Return before the read, not merely before the other gates. The name
        # is caller-supplied and the directory is model-writable, so this is
        # the one gate whose input is unbounded — and `doctor` walks every
        # user's directory on the daemon's start-up path with a 1 MiB ceiling
        # per file, which a directory of large junk names turns into real
        # work for a verdict already decided (ISSUE-341 item 2). The denylist
        # and disabled gates deliberately still read: both name a real skill,
        # and the size and first line are what the `skills overlays` inventory
        # shows a user asking what to delete or re-enable.
        return OverlayInspection(
            skill=skill, path=path, size=None, lines=None, first_line=None,
            reason=OVERLAY_UNKNOWN_SKILL, warnings=(),
        )
    if overlay_denylisted(skill):
        reason = OVERLAY_DENYLISTED
    elif skill in disabled_skills:
        reason = OVERLAY_SKILL_DISABLED

    raw, refusal, size = read_overlay_bytes(
        path, max_bytes=max_read_bytes, dir_fd=dir_fd
    )
    lines: int | None = None
    first_line: str | None = None
    warnings: list[str] = []

    if refusal is not None:
        reason = reason or refusal
    else:
        try:
            text = (raw or b"").decode("utf-8")
        except UnicodeDecodeError:
            reason = reason or OVERLAY_NOT_UTF8
        else:
            effective = overlay_effective_body(text)
            body = [ln for ln in effective.split("\n") if ln.strip()]
            lines = len(body)
            first_line = body[0].strip() if body else ""
            if not body:
                reason = reason or OVERLAY_EMPTY
            elif size is not None and size > OVERLAY_MAX_BYTES:
                reason = reason or OVERLAY_OVER_CAP
            else:
                if size is not None and size > OVERLAY_WARN_BYTES:
                    warnings.append(OVERLAY_WARN_LARGE)
                # The predicate is the demotion itself rather than a second
                # regex over the text: `_demote_overlay_headings` already knows
                # about closed fences, indented hashes and setext underlines,
                # and a warning that disagreed with the rewrite would report a
                # sample inside a code block or miss an underlined heading.
                if _demote_overlay_headings(effective) != effective:
                    warnings.append(OVERLAY_WARN_SHALLOW_HEADING)

    return OverlayInspection(
        skill=skill,
        path=path,
        size=size,
        lines=lines,
        first_line=first_line,
        reason=reason,
        warnings=tuple(warnings),
    )


def _load_user_overlay(
    user_overlay_dir: Path | None,
    skill_name: str,
    bot_name: str,
    bot_dir: str,
    dir_fd: int | None = None,
) -> str | None:
    """Read and render one skill's per-user overlay body, or None.

    Every failure path returns None, so a missing directory, an unreadable file,
    an over-cap one and a denylisted skill all degrade to exactly the prompt
    this skill would have had with no overlay at all. The worst case here is
    that a customization is inert.

    ``dir_fd`` is an open descriptor on ``user_overlay_dir`` (``open_overlay_dir``
    through ``storage.open_user_skill_overlays``). Given one, only the leaf name
    is resolved and it is resolved relative to that descriptor, so the
    components above it are never walked a second time.

    Without one the read falls back to the path, walking every component by
    name — which is what every caller did before ISSUE-344 and what that issue
    exists to remove. **Both production callers get the pair from
    ``storage.open_user_skill_overlays``, which never returns a path without a
    descriptor**, so the fallback is reached only from tests asserting on
    rendering rather than on containment. That sentence was false in the first
    draft of this change and the gap was real: the helper had a third return
    shape for an absent directory, ``(path, None)``, both callers forwarded it,
    and a task creating ``config/skills`` as a symlink inside the window put a
    file from outside the mount into the prompt. The invariant now lives in the
    helper rather than in a rule two call sites have to remember.
    """
    if user_overlay_dir is None or overlay_denylisted(skill_name):
        return None

    path = user_overlay_dir / f"{skill_name}.md"
    # `max_bytes` is the loading cap here, not the absolute read ceiling: past
    # it the file is not loaded at all, so there is nothing to gain by reading
    # it. The CLI passes the larger bound instead, because it has to be able to
    # read a file back in order to shrink it.
    raw, refusal, size = read_overlay_bytes(
        path, max_bytes=OVERLAY_MAX_BYTES, dir_fd=dir_fd
    )
    if refusal == OVERLAY_UNREADABLY_LARGE:
        logger.warning(
            "skill overlay %s is %s bytes (cap %d); not loaded. An overlay "
            "is appended to the bundled body, not a replacement for it.",
            path, size, OVERLAY_MAX_BYTES,
        )
        return None
    if refusal is not None:
        # `debug`, not `warning`, and the level is the whole point. This runs
        # once per eager skill per task, and every condition it reports is one
        # a task can create for itself — a symlink or a FIFO planted at the
        # path, or a `config` entry replaced with a regular file. A `warning`
        # reaches three places: the rotating app log, the admin Logs pane, and
        # — from a `skills show` subprocess, which configures no logging at all,
        # so Python's `lastResort` handler takes it — stderr, where it lands in
        # the model's own tool output. One planted file would repeat in all
        # three on every task for that user. The surface that is supposed to
        # report this is `doctor`'s `config.skill_overlays`, once, on a stated
        # cadence. (It does *not* reach the operator's Talk log channel, which
        # this comment claimed for a while: `LogChannelSubscriber` consumes task
        # events, and `logging_setup` installs a console and a file handler and
        # nothing else.)
        logger.debug(
            "skill overlay %s could not be read (%s); not loaded", path, refusal
        )
        return None
    assert raw is not None

    if len(raw) > OVERLAY_WARN_BYTES:
        # `debug`, for the reason the refusals above are, and it applies harder
        # here: this condition persists, so at `warning` it repeats on every
        # load of this skill for as long as the file is that size — including
        # into the model's own tool output, since a `skills show` subprocess
        # prints a warning bare to stderr. `doctor` reports it once instead.
        logger.debug(
            "skill overlay %s is %d bytes, approaching the %d-byte cap",
            path, len(raw), OVERLAY_MAX_BYTES,
        )

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        logger.warning("skill overlay %s is not valid UTF-8; not loaded", path)
        return None

    body = overlay_effective_body(text)
    if not body:
        return None
    body = _demote_overlay_headings(body)
    return body.replace("{BOT_NAME}", bot_name).replace("{BOT_DIR}", bot_dir)


def load_skills(
    skills_dir: Path,
    skill_names: list[str],
    bot_name: str = "Istota",
    bot_dir: str = "",
    skill_index: dict[str, SkillMeta] | None = None,
    bundled_dir: Path | None = None,
    user_overlay_dir: Path | None = None,
    user_overlay_dir_fd: int | None = None,
) -> str:
    """Load and concatenate selected skill docs, substituting placeholders.

    ``user_overlay_dir`` is the user's ``config/skills/`` directory (None when
    the deployment has no mount, or for a caller with no user in hand). Applying
    the overlay here rather than at the call sites is the point: there are two
    load paths — the eager one in ``executor`` and ``skills show`` — and this
    codebase keeps getting bitten by the two drifting.

    ``user_overlay_dir_fd`` is an open descriptor on that directory, and both
    real callers get the pair from ``storage.open_user_skill_overlays`` rather
    than deriving either half here. Every overlay read then goes through the
    descriptor, so the directory that passed containment is the directory that
    is read — the components above the leaf are model-writable and re-resolving
    them by name is the window ISSUE-344 closed. This function does not close
    the descriptor; the caller that opened it does.
    """
    if not bot_dir:
        bot_dir = bot_name.lower()

    if bundled_dir is None:
        bundled_dir = _BUNDLED_SKILLS_DIR

    # One stat instead of one open per eager skill. Nothing creates this
    # directory — `ensure_user_directories_v2` does not — so on almost every
    # deployment it is absent, and the target is the network mount this repo has
    # already moved every database off.
    #
    # Skipped entirely when a descriptor was supplied, which is both production
    # paths: the descriptor already proves the directory is there and is the
    # contained one, so the stat would be a second, name-based resolution of a
    # model-writable path — the thing being removed — and it can only lie in
    # one direction, dropping an overlay whose fd is still perfectly good
    # because a task swapped the *name* mid-task.
    if (
        user_overlay_dir_fd is None
        and user_overlay_dir is not None
        and not user_overlay_dir.is_dir()
    ):
        user_overlay_dir = None

    parts = []
    for name in skill_names:
        meta = skill_index.get(name) if skill_index else None
        doc_path = _resolve_skill_doc_path(name, meta, skills_dir, bundled_dir)
        if doc_path is not None:
            title = name.replace("-", " ").replace("_", " ").title()
            content = _strip_frontmatter(doc_path.read_text()).strip()
            content = content.replace("{BOT_NAME}", bot_name).replace("{BOT_DIR}", bot_dir)
            block = f"### {title}\n\n{content}"
            overlay = _load_user_overlay(
                user_overlay_dir, name, bot_name, bot_dir,
                dir_fd=user_overlay_dir_fd,
            )
            if overlay:
                block += f"\n\n{OVERLAY_LABEL}\n\n{OVERLAY_PREAMBLE}\n\n{overlay}"
            parts.append(block)

    if not parts:
        return ""

    fingerprint = compute_skills_fingerprint(skills_dir, bundled_dir)
    return f"## Skills Reference (v: {fingerprint})\n\n" + "\n\n".join(parts)


def build_disclosure_index(
    lazy_names: list[str],
    skill_index: dict[str, SkillMeta],
) -> str:
    """Build the "Available skills (load on demand)" prompt section.

    One ``- <name>: <description>`` line per lazy skill, under a header that
    tells the model to run ``istota-skill skills show <name>`` to load the full
    instructions before using the skill. Returns ``""`` when there are no lazy
    skills (so the section is omitted and the prompt stays byte-identical to the
    all-eager path).
    """
    if not lazy_names:
        return ""
    lines = []
    for name in sorted(lazy_names):
        meta = skill_index.get(name)
        desc = (meta.description if meta else "") or ""
        lines.append(f"  - {name}: {desc}")
    header = (
        "- Available skills (load on demand). These skills are relevant to this "
        "task but their full instructions are NOT included below. Before using "
        "one, run `istota-skill skills show <name>` to load its documentation:"
    )
    return header + "\n" + "\n".join(lines)


def compute_skills_fingerprint(
    skills_dir: Path,
    bundled_dir: Path | None = None,
) -> str:
    """Compute a content hash of all skill files for change detection.

    Hashes all skill.toml + skill.md files from both bundled and operator dirs,
    plus legacy _index.toml and *.md files. Sorted by name for determinism.
    Returns the first 12 chars of the hex digest.

    The *user* tree is deliberately not scanned, so editing a per-skill overlay
    does not move the fingerprint and does not fire the "skills changed, here's
    the changelog" notice in ``executor``. That is required behaviour rather
    than an oversight: a changelog that fires because the user edited their own
    overlay, and then says nothing about that edit, is pure noise.
    """
    if bundled_dir is None:
        bundled_dir = _BUNDLED_SKILLS_DIR

    h = hashlib.sha256()

    # Legacy index
    index_path = skills_dir / "_index.toml"
    if index_path.exists():
        h.update(index_path.read_bytes())

    # Legacy flat md files
    for md_file in sorted(skills_dir.glob("*.md")):
        h.update(md_file.name.encode())
        h.update(md_file.read_bytes())

    # Bundled skill directories
    if bundled_dir.is_dir():
        for child in sorted(bundled_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("_") or child.name == "__pycache__":
                continue
            for f in sorted(child.glob("skill.*")):
                h.update(f"{child.name}/{f.name}".encode())
                h.update(f.read_bytes())

    # Operator skill directories
    if skills_dir.is_dir():
        for child in sorted(skills_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("_"):
                continue
            for f in sorted(child.glob("skill.*")):
                h.update(f"override/{child.name}/{f.name}".encode())
                h.update(f.read_bytes())

    return h.hexdigest()[:12]


#: The web UI's module pages, keyed by module, each spelled under `{web_url}`.
#: `render_body_placeholders` lists only the modules on for the user, so the
#: `webui` skill never links a page its reader's navigation hides.
WEB_MODULE_PAGES: dict[str, str] = {
    "briefings": "Briefings: `{web_url}/briefings`, and their settings at `{web_url}/briefings/settings`",
    "feeds": "Feeds: `{web_url}/feeds`, `{web_url}/feeds/settings`",
    "location": "Location: `{web_url}/location`, `{web_url}/location/history`, `{web_url}/location/settings`",
    "health": (
        "Health: `{web_url}/health`, `{web_url}/health/stats`, `{web_url}/health/labs`, "
        "`{web_url}/health/medications`, `{web_url}/health/immunizations`, "
        "`{web_url}/health/history`, `{web_url}/health/documents`, `{web_url}/health/settings`"
    ),
    "money": (
        "Money: `{web_url}/money`, `{web_url}/money/transactions`, "
        "`{web_url}/money/reports/income-statement`, `{web_url}/money/reports/balance-sheet`, "
        "`{web_url}/money/taxes`, `{web_url}/money/portfolio`, `{web_url}/money/settings`"
    ),
}


def _web_module_pages(config, user_id: str) -> str:
    lines = [
        f"- {pages}" for module, pages in WEB_MODULE_PAGES.items()
        if config.is_module_enabled(user_id, module)
    ]
    return "\n".join(lines) or "- None: every module is switched off for this user."


def render_body_placeholders(text: str, config, user_id: str) -> str:
    """Fill the per-task placeholders of a loaded skill body.

    The one renderer for the eager path and `skills show`, so a body pulled
    from the menu reads the same as one loaded eagerly. `load_skills` has
    already filled `{BOT_NAME}` and `{BOT_DIR}`. `{user_id}` goes last, since
    other values are spelled from it.
    """
    from istota.storage import get_user_scripts_path
    from istota.webui.origin import WEB_UI_BASE_PATH, web_ui_url

    scripts_dir = get_user_scripts_path(user_id, config.bot_dir_name)
    if config.has_workspace and config.workspace_path is not None:
        scripts_dir = str(config.workspace_path / scripts_dir.lstrip("/"))
    ws_root = config.workspace_root(user_id)
    workspace = str(ws_root) if ws_root is not None else f"/Users/{user_id}"

    # Before `{web_url}`, whose value the module lines carry.
    if "{web_module_pages}" in text:
        text = text.replace("{web_module_pages}", _web_module_pages(config, user_id))
    text = text.replace("{scripts_dir}", scripts_dir)
    text = text.replace("{workspace}", workspace)
    text = text.replace("{storage}", config.storage_label)
    text = text.replace("{web_url}", web_ui_url(config) or WEB_UI_BASE_PATH)
    return text.replace("{user_id}", user_id)


def load_skills_changelog(
    skills_dir: Path,
    bundled_dir: Path | None = None,
) -> str | None:
    """Load CHANGELOG.md — check bundled dir first, then operator dir."""
    if bundled_dir is None:
        bundled_dir = _BUNDLED_SKILLS_DIR

    # Check bundled skills directory first
    bundled_changelog = bundled_dir / "CHANGELOG.md"
    if bundled_changelog.exists():
        content = bundled_changelog.read_text().strip()
        if content:
            return content

    # Fall back to operator skills directory
    changelog_path = skills_dir / "CHANGELOG.md"
    if changelog_path.exists():
        content = changelog_path.read_text().strip()
        return content if content else None

    return None


def eligible_skill_names(
    skill_index: dict[str, SkillMeta],
    exclude: set[str],
    disabled_skills: set[str] | None = None,
    is_admin: bool = True,
    enabled_experimental_features: frozenset[str] = frozenset(),
) -> list[str]:
    """Sorted names of skills eligible to be surfaced to the model.

    Excludes ``exclude`` (already-selected), ``always_include`` skills (already
    loaded eager), disabled skills, ``admin_only`` skills for non-admins,
    experimental skills whose ``skill_<name>`` flag isn't enabled, and skills
    with unmet dependencies. The on-demand menu catalogue uses this so the model
    self-selects from the full eligible menu.

    Note: no resource gate. The catalogue surfaces the full eligible menu so the
    model self-selects; re-narrowing it to a resource match would defeat that.
    No bundled
    skill currently declares ``resource_types`` anyway — the former holdouts
    (``notes`` / ``spec`` / ``todos``) are doc-only convention skills with
    sensible defaults (``notes`` falls back to ``{BOT_DIR}/notes/``) and dropped
    the field. The gate mechanism stays for any future resource-backed skill.
    """
    disabled = disabled_skills or set()
    names = []
    for name in sorted(skill_index):
        if name in exclude:
            continue
        meta = skill_index[name]
        if meta.always_include:
            continue
        if name in disabled:
            continue
        if meta.admin_only and not is_admin:
            continue
        if meta.experimental and f"skill_{name}" not in enabled_experimental_features:
            continue
        if not _check_dependencies(meta):
            continue
        names.append(name)
    return names
