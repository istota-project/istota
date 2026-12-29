"""Type definitions for the skill plugin system."""

from dataclasses import dataclass, field


@dataclass
class EnvSpec:
    """Declarative env var wiring specification.

    Defined in skill.md frontmatter as an ``env`` list of JSON objects.
    Each spec describes how to resolve one environment variable for
    the Claude subprocess.
    """

    var: str
    source: str  # "config" | "template_file" | "user_id" | "secret" | "setup_env"
    # For source="config".
    #
    # There is no per-user variant, and DEVELOPER_REPOS_DIR is why it was
    # tried: an EnvSpec cannot interpolate a user id, and that variable has to
    # be scoped because it is `code_review`'s containment root. The answer is
    # `from: setup_env` instead — the developer skill's hook derives it from
    # the same helper that creates and scrubs the subtree, so one place knows
    # the layout. A manifest entry could not have been overridden by that hook
    # in any case: `execute_task` merges `build_skill_env` first and the hooks
    # second, both under `if k not in env`, so the manifest wins silently.
    config_path: str = ""
    # Guard: dotted config path(s) that must all be truthy. Accepts a
    # single string ("developer.gitlab_token") or a list of strings
    # (["developer.enabled", "developer.gitlab_token"]) — all paths in
    # the list must be truthy for the spec to resolve.
    when: "str | list[str]" = ""
    # For source="template_file"
    template: str = ""
    user_path_fn: str = ""
    # For source="secret"
    service: str = ""
    key: str = ""
    # Marks this var as a credential — routed through the skill proxy and
    # stripped from Claude's subprocess env. Used by derive_credential_set
    # / derive_skill_credential_map (Phase 3) to compute the proxy auth map
    # from manifests.
    sensitive: bool = False
    # A sensitive value resolved from config is the instance's, not the
    # user's (the bot's Nextcloud app password, the shared mailbox's
    # passwords), so it reaches the declaring skill's CLI by injection only and
    # is never served by name (ISSUE-1062). ``by_name`` opts one back in: the
    # developer skill's forge tokens, which its git credential helper fetches
    # with `istota-credential env` inside the sandbox when the broker is off.
    by_name: bool = False
    # Resolves only for an admin's task with a `DeveloperScope`. For an operator
    # credential the broker's forge bindings already keep to those tasks: the
    # developer skill's forge tokens, which reached every user's task through
    # this spec alone (ISSUE-1104).
    admin_only: bool = False
    # Withhold this var from Claude's subprocess and hand it to the skill proxy
    # instead — same routing as ``sensitive``, but without the credential
    # semantics (no auto-authorization, no manifest lookup, no
    # per-skill scoping). For non-secret values the model still must not have:
    # today that means paths to SQLite files (HEALTH_DB_PATH, LOCATION_DB_PATH).
    # Knowing the path is harmless on its own — the file is masked out of the
    # sandbox — but a var that names a database belongs with the host-side CLI
    # that opens it, not in the env of the thing we don't trust.
    proxy_only: bool = False
    # Migration helper: read this os.environ var if primary resolution
    # fails. Honored on the value path only — derive_authorized_skills
    # passes ``fallbacks_disabled=True`` so an instance-wide
    # EnvironmentFile value cannot fan out to per-user auto-authorization.
    fallback_var: str = ""
    # If true, the spec resolves only when CalDAV discovery returned at
    # least one calendar for this user (preserves the existing per-user
    # privacy gate on CALDAV credentials).
    gate_has_discovered_calendars: bool = False


@dataclass
class SkillMeta:
    """Metadata for a skill, loaded from skill.md frontmatter (or legacy _index.toml)."""

    name: str
    description: str
    always_include: bool = False
    admin_only: bool = False
    # A name in `istota.permissions.PERMISSIONS` the user must hold, which every
    # admin does. A name that is not in it withholds the skill from everyone.
    requires_permission: str = ""
    keywords: list[str] = field(default_factory=list)
    resource_types: list[str] = field(default_factory=list)
    source_types: list[str] = field(default_factory=list)
    file_types: list[str] = field(default_factory=list)
    companion_skills: list[str] = field(default_factory=list)
    exclude_skills: list[str] = field(default_factory=list)
    env_specs: list[EnvSpec] = field(default_factory=list)
    # The manifest has an `env` that could not be read in full, so `env_specs` is
    # empty and nothing says which variables are credentials:
    # `dispatch_setup_env_hooks` drops what the skill's hook returns.
    env_refused: bool = False
    dependencies: list[str] = field(default_factory=list)
    # Backing-service capabilities this skill needs (e.g. "browser", "devbox").
    # When a required capability isn't available in the loaded config — the
    # service isn't deployed, the default on a fresh install — the skill
    # is folded into the effective disabled set (dropped from selection AND the
    # on-demand menu). Config.available_capabilities() maps names to config
    # flags; the gate is resolved by effective_disabled_skills().
    requires_capability: list[str] = field(default_factory=list)
    exclude_memory: bool = False
    exclude_persona: bool = False
    cli: bool = False  # skill has a CLI (istota-skill <name>)
    # Whether a guest's turn in a shared room may use this skill, since a
    # guest's turn withholds every other (`room_scopes`). "safe" only for a skill shown
    # to read nothing user-specific; anything else, including a value the loader
    # does not recognise, is "private", so a skill added later fails closed.
    shared_room: str = "private"
    # Whether a task limited to approved hosts may use this skill without a
    # `skill:` grant (`rooms.scopes.reach_for_task`). "local" only for Istota or a
    # service the operator configured, where the model cannot pick a destination;
    # anything else, including a value the loader does not recognise, is
    # "external", so a skill added later fails closed.
    egress: str = "external"
    # Experimental skill — operator must opt in via the matching
    # ``skill_<name>`` entry in ``[experimental] features``. Filtered out of
    # ``select_skills`` otherwise.
    experimental: bool = False
    # Where the skill was loaded from (for doc/code resolution)
    skill_dir: str = ""
    # Importable package that holds the skill's CLI (`python -m <module>`) and
    # optional setup_env hook. Empty means the bundled default istota.skills.<name>.
    module: str = ""
    # "bundled" | "plugin" | "operator" | "legacy": which discovery layer
    # produced the entry that won. Reported by doctor and `skills list`.
    origin: str = ""
    # "<dist-name> <version>" for plugins, empty otherwise.
    plugin_dist: str = ""


def is_plugin(meta: SkillMeta) -> bool:
    """Whether a plugin package runs this skill.

    Keyed on ``module``, never on ``origin``: an operator entry over a plugin
    has ``origin="operator"`` and inherits the module, and must keep every
    rule a plugin is held to.
    """
    return meta.module != ""


def plugin_label(meta: SkillMeta) -> str:
    """``<dist> <version>``, or the package when the entry point had no distribution."""
    return meta.plugin_dist or meta.module


@dataclass(frozen=True)
class PluginProblem:
    """Why one ``istota.skills`` entry point is not in the index.

    ``reason`` is one of ``bad_name``, ``reserved_name``, ``bad_value``,
    ``module_not_found``, ``not_a_package``, ``namespace_package``,
    ``shadowed``, ``no_skill_md``, ``unparseable_skill_md``,
    ``forbidden_manifest_field``, ``forbidden_env_spec``, ``duplicate_plugin``,
    ``duplicate_env_var``, ``clashes_with_bundled``. ``dist`` is
    ``"<name> <version>"``, or empty for an entry point with no distribution.
    """

    name: str
    dist: str
    reason: str
