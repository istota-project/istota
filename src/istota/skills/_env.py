"""Declarative env var resolver for skill plugin system.

Processes EnvSpec declarations from skill manifests to build
environment variables for the Claude subprocess.
"""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from ._types import EnvSpec, SkillMeta, is_plugin

logger = logging.getLogger("istota.skills_env")


@dataclass
class EnvContext:
    """Context passed to env resolution and setup_env hooks."""

    config: object  # Config
    task: object  # db.Task
    user_resources: list  # list[db.UserResource]
    user_config: object | None  # UserConfig | None
    user_temp_dir: Path
    is_admin: bool
    # Optional: list of (calendar_id, display_name, default) tuples returned
    # by CalDAV discovery. Empty when no discovery has run or the user has
    # no calendars. Consumed by EnvSpec.gate_has_discovered_calendars.
    discovered_calendars: list = field(default_factory=list)
    # The task's `DeveloperScope`, or None where it may not do development.
    developer: object | None = None
    # `CommitIdentity` of the task's user, or None. Read only with a `DeveloperScope`.
    commit_identity: object | None = None


def needs_discovered_calendars(
    skill_names: list[str], skill_index: dict[str, SkillMeta],
) -> bool:
    """Whether any named skill has a spec behind ``gate_has_discovered_calendars``.

    Lets a caller skip CalDAV discovery, about a dozen PROPFINDs, for a task
    whose skill never reads what it finds (ISSUE-931).
    """
    for skill_name in skill_names:
        meta = skill_index.get(skill_name)
        if meta is None:
            continue
        for spec in meta.env_specs:
            if spec.gate_has_discovered_calendars:
                return True
    return False


def _resolve_config_path(config: object, dotted_path: str) -> object:
    """Resolve a dotted path like 'browser.api_url' against a Config object."""
    obj = config
    for part in dotted_path.split("."):
        obj = getattr(obj, part, None)
        if obj is None:
            return None
    return obj


def _resolve_env_spec(
    spec: EnvSpec,
    ctx: EnvContext,
    *,
    fallbacks_disabled: bool = False,
) -> str | None:
    """Resolve a single EnvSpec to an env var value, or None to skip.

    ``fallbacks_disabled``: when True, ``spec.fallback_var`` is ignored.
    derive_authorized_skills passes True so an instance-wide
    EnvironmentFile fallback cannot trigger per-user auto-authorization.
    """
    # Ahead of the fallback too, or an operator's environment would hand it on.
    if spec.admin_only and (ctx.developer is None or not ctx.is_admin):
        return None
    val = _resolve_env_spec_primary(spec, ctx)
    if val is not None:
        return val
    if not fallbacks_disabled and spec.fallback_var:
        fallback = os.environ.get(spec.fallback_var)
        if fallback:
            return fallback
    return None


def _resolve_env_spec_primary(spec: EnvSpec, ctx: EnvContext) -> str | None:
    """Primary resolution (no fallback_var)."""
    # Pre-filters: gates apply regardless of source.
    if spec.gate_has_discovered_calendars and not ctx.discovered_calendars:
        return None

    if spec.source == "config":
        # Guard check (intentionally falsy-aware: empty string / 0 / False
        # all mean "feature disabled"). ``when`` is either a string or a
        # list of strings — all listed paths must be truthy.
        if spec.when:
            paths = spec.when if isinstance(spec.when, list) else [spec.when]
            for path in paths:
                if not _resolve_config_path(ctx.config, path):
                    return None
        val = _resolve_config_path(ctx.config, spec.config_path)
        # Skip only when truly absent; downstream skills decide what to do
        # with empty strings or numeric zeros.
        if val is None:
            return None
        return str(val)

    elif spec.source == "user_id":
        return getattr(ctx.task, "user_id", None) or None

    elif spec.source == "setup_env":
        # Value comes from a setup_env(ctx) hook; the manifest entry exists so
        # derive_credential_set / derive_skill_credential_map see the var
        # (especially when sensitive=true).
        #
        # Usually the *declaring* skill's own hook, but not necessarily — hooks
        # are dispatched over the whole index and their output is merged into
        # one dict, so a skill may declare a var another skill's hook produces.
        # `code_review` declares DEVELOPER_REPOS_DIR that way; the developer
        # skill's hook is what sets it. Declaring it is still worth doing: it
        # is how the var appears in the manifest-derived sets, and it is where
        # a reader looks to find out the CLI needs it.
        return None

    elif spec.source == "secret":
        # Per-user encrypted secret resolved from the secrets table.
        if not spec.service or not spec.key:
            return None
        from istota.credentials import store as secrets_store  # noqa: PLC0415

        db_path = getattr(ctx.config, "db_path", None)
        user_id = getattr(ctx.task, "user_id", None)
        if not db_path or not user_id:
            return None
        return secrets_store.get_secret(db_path, user_id, spec.service, spec.key)

    elif spec.source == "template_file":
        # Auto-create from template if missing, return path
        mount = getattr(ctx.config, "workspace_path", None)
        if not mount:
            return None

        # Resolve user path via storage function
        from .. import storage
        path_fn = getattr(storage, spec.user_path_fn, None)
        if path_fn is None:
            logger.warning("Unknown user_path_fn: %s", spec.user_path_fn)
            return None

        task = ctx.task
        config = ctx.config
        nc_path = path_fn(task.user_id, config.bot_dir_name)
        full_path = mount / nc_path.lstrip("/")

        template_obj = getattr(storage, spec.template, None)
        if template_obj is not None:
            # Some templates accept format args
            try:
                content = template_obj.format(user_id=task.user_id)
            except (KeyError, IndexError):
                content = template_obj
            # The path is in the user's tree, which their tasks write: the
            # directories are walked from the user root with no link followed
            # and the seed is created only where nothing is at the name, so a
            # dangling link planted there is not written through (ISSUE-723).
            from ..workspace.writes import open_or_create_dir_below

            user_root = config.workspace_root(task.user_id)
            try:
                if user_root is None:
                    raise ValueError("no user root")
                dir_fd = open_or_create_dir_below(user_root, full_path.parent)
            except (OSError, ValueError) as e:
                logger.warning(
                    "template_file_refused var=%s error=%s",
                    spec.var, getattr(e, "errno", None) or type(e).__name__,
                )
                return None
            try:
                storage.create_file_if_absent(Path(full_path.name), content, dir_fd=dir_fd)
            finally:
                os.close(dir_fd)

        return str(full_path)

    else:
        logger.warning("Unknown env spec source: %s (var=%s)", spec.source, spec.var)
        return None


def model_credential_spec(spec) -> bool:  # noqa: ANN001
    """Whether a manifest `env:` entry would hand out a model credential: its
    variable is one (`llm.providers.is_model_credential_name`), or its
    `config_path` reads a provider, the model-listing key file or the CLI's
    auth mode, or native's legacy key fields, which still hold a provider key
    for one release. Such an entry is refused, the rest of the skill kept."""
    from istota.llm.providers import is_model_credential_name

    if is_model_credential_name(spec.var):
        return True
    path = (spec.config_path or "").strip()
    return path.startswith(("providers.", "brain.native.extra_headers.")) or path in (
        "models.anthropic_listing_key_file", "brain.claude_code.auth",
        "brain.native.api_key", "brain.native.extra_headers",
    )


def _without_model_credentials(skill_name: str, result: dict) -> dict:
    """A hook's env minus every model credential name, each refusal logged.

    Here, in the dispatcher, because the task env, the scheduler's skill-task
    env and heartbeat all merge hook output, and a hook can read
    `os.environ`."""
    from istota.llm.providers import is_model_credential_name

    out = {}
    for key, value in result.items():
        if is_model_credential_name(key):
            logger.warning(
                "setup_env_refused skill=%s var=%s: a setup_env hook may not "
                "return a model credential", skill_name, key,
            )
            continue
        out[key] = value
    return out


def build_skill_env(
    skill_names: list[str],
    skill_index: dict[str, SkillMeta],
    ctx: EnvContext,
) -> dict[str, str]:
    """Resolve every EnvSpec for every skill in ``skill_names``.

    Phase 3: callers pass ``authorized_skills`` (selected ∪ auto-authorized
    via credential presence). Resolves both sensitive and non-sensitive
    specs; ``None`` results never overwrite a previously-resolved value.

    Conflict semantics: if two skills declare the same var with different
    non-None values, last-write-wins by iteration order on the input list,
    and ``logger.warning`` fires so the conflict is observable. The
    ``NC_*`` co-declaration on ``nextcloud`` and ``files`` is the common
    case; both resolve to the same config value, so no warning fires.
    """
    env: dict[str, str] = {}
    for skill_name in skill_names:
        meta = skill_index.get(skill_name)
        if not meta or not meta.env_specs:
            continue
        for spec in meta.env_specs:
            if not spec.var:
                continue
            if model_credential_spec(spec):
                logger.warning(
                    "env_spec_refused skill=%s var=%s: a model credential comes "
                    "from [brain.claude_code] auth and the provider's key, never "
                    "from a skill manifest", skill_name, spec.var,
                )
                continue
            try:
                val = _resolve_env_spec(spec, ctx)
            except Exception as e:
                logger.warning(
                    "Failed to resolve env var %s for skill %s: %s",
                    spec.var, skill_name, e,
                )
                continue
            if val is None:
                continue
            existing = env.get(spec.var)
            if existing is not None and existing != val:
                logger.warning(
                    "env_conflict skill=%s var=%s overwrote earlier value "
                    "(two manifests declared the same var with different "
                    "resolutions)",
                    skill_name, spec.var,
                )
            env[spec.var] = val
    return env


def build_identity_env(
    skill_index: dict[str, SkillMeta],
    ctx: EnvContext,
) -> dict[str, str]:
    """Resolve only ``source="user_id"`` (pure-identity, non-sensitive) env
    specs across the *whole* index.

    These vars (e.g. ``MONEY_USER`` / ``FEEDS_USER``) are just the task's user
    id — always safe and required for a skill to run at all. Unlike config- or
    secret-derived vars (which stay gated on ``authorized_skills`` for env
    minimisation), identity vars must be resolved for every skill, because a
    *menu-loaded* skill (the model self-selects it at runtime) is neither
    eagerly selected nor credential-authorized and would otherwise be missing
    its id ("MONEY_USER not set"). Mirrors how ``dispatch_setup_env_hooks``
    iterates the full index. ``None`` results are skipped.
    """
    env: dict[str, str] = {}
    for meta in skill_index.values():
        for spec in meta.env_specs:
            if not spec.var or spec.source != "user_id" or spec.sensitive:
                continue
            val = _resolve_env_spec(spec, ctx)
            if val is not None:
                env.setdefault(spec.var, val)
    return env


def dispatch_setup_env_hooks(
    selected_skills: list[str],
    skill_index: dict[str, SkillMeta],
    ctx: EnvContext,
    *,
    withheld: "frozenset[str] | set[str]" = frozenset(),
) -> dict[str, str]:
    """Call setup_env() hooks on skill Python modules that export them.

    Iterates the full skill_index (not just ``selected_skills``) so hooks
    can preserve selection-independent behavior — e.g. the developer hook
    writes git credential helpers whenever the user has tokens configured,
    regardless of whether Pass 1 / Pass 2 picked the skill. Each hook is
    expected to self-gate on its config / context.

    The ``selected_skills`` argument is retained for signature
    compatibility with older callers; it is no longer consulted.

    Returns merged env vars from all hooks. Merging is ``env.update``, so if
    two hooks ever return the same key the last one dispatched wins — the
    iteration order is ``skill_index``'s, which is not something to rely on.
    Today no key is returned by more than one hook.

    One reserved key: ``executor.HOOK_PATH_PREPEND_KEY``
    (``ISTOTA_PATH_PREPEND``), an os.pathsep-separated list of directories to
    prepend to the model's PATH. A hook cannot simply return ``PATH`` —
    ``build_claude_env`` has already set it, and the executor's merge keeps
    the existing value — so this is the explicit way to ask. The executor
    consumes it, applies it to the model's environment only, and drops it;
    it is deliberately kept out of the environment handed to host-side skill
    CLIs, which is a security property rather than tidiness. See the
    application site in ``execute_task``.

    ``withheld`` names skills a restricted task withholds (``room_scopes``). Their
    hooks still run, because some have side effects the rest of the task relies
    on (the developer hook scrubs credentials out of the repos before anything
    can bind them), but what they return is dropped: ``HEALTH_DB_PATH`` and its
    siblings come from here, over the whole index, so no authorization gate
    downstream would otherwise remove them. The same goes for a skill whose
    ``env`` was refused (``meta.env_refused``): the marks that keep a hook's
    credential from the model went with it.

    A plugin (``is_plugin``) is held tighter, since its package is not ours: an
    import that raises anything is logged at ERROR and the skill skipped, and
    the module is not imported again in this process (Python drops a failed
    module from ``sys.modules``, so each task would otherwise re-run its
    top-level code with the daemon's environment). Its hook output keeps only
    the variables its manifest declares ``from: setup_env``: the merge is one
    dict, so an undeclared key could replace a bundled skill's value or reach
    the model's env. A bundled module's non-``ImportError`` still propagates.
    """
    import importlib

    from istota.lib.skill_module import add_plugin_path

    from ._loader import resolve_skill_module

    env = {}
    for skill_name, meta in skill_index.items():
        if not meta or not meta.skill_dir:
            continue

        module_name = resolve_skill_module(skill_name, skill_index)
        plugin = is_plugin(meta)
        if plugin:
            if module_name in _FAILED_PLUGIN_MODULES:
                continue
            add_plugin_path()
            try:
                mod = importlib.import_module(module_name)
            except Exception as e:
                _FAILED_PLUGIN_MODULES.add(module_name)
                logger.error(
                    "skill plugin %s (%s) failed to import and is skipped: %s: %s",
                    skill_name, module_name, type(e).__name__, e,
                )
                continue
        else:
            try:
                mod = importlib.import_module(module_name)
            except ImportError:
                continue

        setup_fn = getattr(mod, "setup_env", None)
        if setup_fn is not None:
            try:
                result = setup_fn(ctx)
                if isinstance(result, dict) and skill_name not in withheld and not meta.env_refused:
                    if plugin:
                        result = _declared_hook_output(skill_name, meta, result)
                    env.update(_without_model_credentials(skill_name, result))
            except Exception as e:
                logger.warning(
                    "setup_env() failed for skill %s: %s", skill_name, e,
                )
    return env


# Per process: a plugin package that raised at import, and the plugins already
# warned about an undeclared hook key. A plugin changes only across a restart.
_FAILED_PLUGIN_MODULES: set[str] = set()
_WARNED_UNDECLARED: set[str] = set()


def _declared_hook_output(skill_name: str, meta: SkillMeta, result: dict) -> dict:
    """A plugin hook's output minus every key its manifest does not declare."""
    declared = {spec.var for spec in meta.env_specs if spec.source == "setup_env"}
    kept = {key: value for key, value in result.items() if key in declared}
    dropped = sorted(str(key) for key in result if key not in declared)
    if dropped and skill_name not in _WARNED_UNDECLARED:
        _WARNED_UNDECLARED.add(skill_name)
        logger.warning(
            "setup_env_dropped skill=%s vars=%s: a plugin's hook may return only "
            "the variables its manifest declares from setup_env",
            skill_name, ",".join(dropped),
        )
    return kept
