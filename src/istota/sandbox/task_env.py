"""Assembling one task's runtime environment: the model's env, the two proxies.

Extracted verbatim from ``execute_task``, where it was ~320 lines producing
seven locals the rest of that function read. What lives here is the model's
environment, the three-way credential split behind it, the two proxy objects
and the sandbox's read-only bind list.

Both context managers are **constructed** here and **entered by the caller**.
That is not a lifetime this module could own: the proxies have to be live
across the primary brain call, the reroute and the fallback call, which is
what the ``ExitStack`` in ``execute_task`` expresses. A ``with`` here would
close them before the brain ran.

Four orderings inside ``build_task_runtime`` are load-bearing and are
preserved as written:

1. ``proxy_base_env`` is snapshotted *before* ``ISTOTA_SANDBOXED`` is set,
   because the proxy runs skills host-side where that marker would be a lie.
2. ``_split_credential_env`` is called twice, proxy-only first, and the second
   call operates on the residue of the first.
3. ``HOOK_PATH_PREPEND_KEY`` is consumed after the ``hook_env`` merge, which
   skips it by name; it reaches neither ``env`` nor the proxy snapshot.
4. Both ISSUE-410 reachability top-ups run *after* both credential splits, so
   a name a manifest declared ``sensitive`` stays where the split put it
   rather than being read back out of the daemon's environment.

And two predicates that look like one and are not: the network-proxy gate
reads ``config.security.sandbox_enabled`` (what the operator asked for) while
the sandboxed marker reads ``effective_sandboxing`` (what they got). A reader
will want to unify them; they must not. The case where they differ —
``network.enabled`` on, bwrap unavailable — is a real deployment.
"""

from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ..credentials.forge_accounts import (
    commit_identity,
    load_accounts,
    user_developer,
    with_forge_accounts,
)
from ..lib.timezones import is_valid_timezone
from ..lib.workspace_marker import mount_env
from ..outbound import url_policy
from ..outbound.checkpoint import Checkpoint
from ..outbound.client import HOLD_VAR, SOCKET_VAR
from ..rooms.site_rules import SiteRules
from .claude_runtime_env import without_claude_runtime_env
from .developer_dir import DEVELOPER_DIR_NAME
from .developer_scope import DeveloperScope, developer_scope
from .forge_cli import FORGES
from .host_paths import ATTACHMENTS_DIR_VAR

if TYPE_CHECKING:
    from collections.abc import Mapping

    from istota import db
    from istota.config import Config
    from .network_proxy import NetworkProxy
    from .skill_proxy import SkillProxy

logger = logging.getLogger(__name__)

USER_TZ_VAR = "ISTOTA_USER_TZ"
# A zone never chosen is a default state, not a fault, so it is said once per
# user per process rather than on every task.
_UNSET_TZ_WARNED: set[str] = set()


def user_timezone_env(
    config: Config,
    task: db.Task,
    *,
    conn: "db.sqlite3.Connection | None" = None,
) -> dict[str, str]:
    """``{USER_TZ_VAR: zone}`` for a task's env, or ``{}`` with a WARNING when
    the user never chose a zone or it does not load here. Callers pop the name
    first, so ``{}`` means unset rather than whatever the env inherited.

    The zone the prompt header names (`executor.task_timezone_name`), read from
    the live profile on every call so a change between two runs reaches the
    next (ISSUE-099). A user who never chose one is left unset rather than
    handed ``UTC``, so a script that needs the user's day stops instead of
    running on a zone nobody picked (#978); their prompt header, cron jobs and
    briefings still read UTC.
    """
    from istota.executor import task_timezone_name

    zone = task_timezone_name(config, task.user_id, conn=conn, task=task, default="")
    if not zone:
        if task.user_id not in _UNSET_TZ_WARNED:
            _UNSET_TZ_WARNED.add(task.user_id)
            logger.warning(
                "user %r never chose a timezone; %s left unset", task.user_id, USER_TZ_VAR,
            )
        return {}
    if not is_valid_timezone(zone):
        logger.warning(
            "user %r has timezone %r, which this server cannot load; "
            "%s left unset", task.user_id, zone, USER_TZ_VAR,
        )
        return {}
    return {USER_TZ_VAR: zone}


@dataclass
class TaskRuntime:
    """What one task needs to run, minus the prompt.

    Every field is read by ``execute_task`` after the call: ``env`` and the two
    sockets go onto the ``BrainRequest``, the two context managers are entered
    in its ``ExitStack``, and ``extra_ro_binds`` / ``authorized_skills`` are
    captured by the sandbox wrap closures. ``checkpoint`` is started before the
    proxies and closed once they have stopped.
    """

    env: dict[str, str]
    # Constructed, not entered. See the module docstring.
    proxy_ctx: SkillProxy | None
    proxy_sock: Path | None
    net_proxy_ctx: NetworkProxy | None
    net_proxy_sock: Path | None
    extra_ro_binds: list[Path]
    # The union of the selected skills and the ones credential presence
    # auto-authorizes — not ``selected_skills``. `build_bwrap_cmd`'s docstring
    # says why the distinction decides what gets bound.
    authorized_skills: frozenset[str]
    # What the caller hands `build_bwrap_cmd` and `native_fs_roots`, so the bind
    # covers the cache this runtime's env names.
    developer: DeveloperScope | None
    # Constructed, not started. None for a heartbeat check.
    checkpoint: Checkpoint | None
    # Applied by the sandbox exec wrapper, never by the daemon or skill proxy.
    sandbox_env: dict[str, str] = field(default_factory=dict)


def _vault_credentials(config: Config, user_id: str) -> dict[str, str]:
    """The user's shared-credential namespace, or an empty mapping.

    One ``get_service_secrets`` call, which is what makes this one read rather
    than a scan plus a read per name. It cannot return the vault passphrase:
    that row is in the ``vault`` service and this asks for
    ``vault_entries``, which is the structural half of why the two are separate
    services rather than one with an exemption.

    Never raises. A task must not fail to start because a user's credentials
    could not be read, and an empty namespace is a feature that is absent
    rather than a feature that is broken.
    """
    if not config.db_path or not user_id:
        return {}
    try:
        from istota.credentials import store as secrets_store
        from istota.credentials.names import VAULT_ENTRY_SERVICE, vault_isolation_refusal

        if vault_isolation_refusal(config, user_id):
            return {}

        return secrets_store.get_service_secrets(
            Path(config.db_path), user_id, VAULT_ENTRY_SERVICE,
        )
    except Exception as exc:
        logger.warning(
            "could not read shared credentials for %s: %s", user_id, exc,
        )
        return {}


def _write_credential_shim(user_temp_dir: Path) -> Path | None:
    """Copy ``credential_shim.py`` to where the model can run it by name.

    A per-task file rather than a console script because the directory has to
    go on the *model's* PATH and on nothing else, and because it is placed and
    removed with the task rather than with the installed package. That module's
    own docstring carries the argument; it is not about reachability, since
    ``istota-skill`` is an entry point and runs in the sandbox quite happily.

    Atomic, because tasks for one user run as threads in one process and share
    ``user_temp_dir``; a plain truncate-then-write can be read half-finished by
    a wrapper another task is running right now (``skills/developer._atomic_write``
    is where that was paid for).

    **The directory's mode is asserted on an ``O_NOFOLLOW`` descriptor rather
    than passed to ``mkdir``.** ``mkdir(mode=…)`` applies only to a directory
    the call creates, and ``user_temp_dir`` persists across tasks — so a
    pre-existing one keeps whatever mode it had, which is the rule
    ``.claude/rules/whatsapp.md`` states for the Baileys session directory and
    ``setup_wizard._write_private`` states for a file. The same open is what refuses a
    symlink standing at that name: the read-only re-bind in ``sandbox_plan``
    stops a task planting one, and this is what covers a deployment that
    already had one when the bind arrived.

    Returns the directory to prepend to the model's PATH, or ``None`` where
    nothing could be written — in which case the model simply has no such
    program, which is a degraded feature rather than a failed task.

    **The read is pinned to UTF-8 and the handler catches ``ValueError`` beside
    ``OSError``**, which is what makes that contract structural rather than
    hopeful. ``Path.read_text()`` with no encoding resolves to the locale's,
    the module carries non-ASCII prose, and a non-UTF-8 locale would therefore
    raise ``UnicodeDecodeError`` — a ``ValueError``, straight past an
    ``OSError`` handler and out of ``build_task_runtime``, which
    ``execute_task`` does not guard. ``write_text_atomic`` already defaults to
    UTF-8 on the way out, so only the read side was locale-dependent.
    """
    from istota.lib.atomic_write import write_text_atomic
    from .credential_shim import SHIM_MODE, shim_path

    dest = shim_path(user_temp_dir)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True, mode=SHIM_MODE)
        fd = os.open(
            dest.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        )
        try:
            os.fchmod(fd, SHIM_MODE)
        finally:
            os.close(fd)
        source = Path(__file__).resolve().parent / "credential_shim.py"
        write_text_atomic(
            dest, source.read_text(encoding="utf-8"), mode=SHIM_MODE,
        )
    except (OSError, ValueError) as exc:
        logger.error("could not install the credential shim: %s", exc)
        return None
    return dest.parent


def build_task_runtime(
    config: Config,
    task: db.Task,
    *,
    user_temp_dir: Path,
    control_dir: Path,
    task_attempt: int,
    selected_skills: list[str],
    skill_index: dict,
    is_admin: bool,
    user_resources: list,
    user_config: object | None,
    site_rules: SiteRules,
    discovered_calendars: list | None = None,
    withheld_scopes: frozenset[str] = frozenset(),
    restricted: bool | None = None,
    turn_author: str = "own",
    isolated_browser: bool = True,
    group_ids: "list[str] | None" = None,
    conn: "db.sqlite3.Connection | None" = None,
    egress_hosts: frozenset[str] | None = None,
    granted_hosts: frozenset[str] = frozenset(),
    egress_withheld: frozenset[str] = frozenset(),
    egress_subject: str | None = None,
    egress_log: Path | None = None,
    send_mail_policy: bool = False,
    mail_trigger: "Mapping[str, object] | None" = None,
    posture_gmail: bool = False,
    record_traffic: bool = True,
) -> TaskRuntime:
    """Build the model's environment and the per-task proxies for one attempt.

    ``withheld_scopes`` is what this task may not reach: every scope on a
    guest's turn or a task no member asked in a shared room
    (``room_scopes.withheld_for_task``), empty everywhere else. Three of the
    disclosure gate's reach seams are here, and each is needed because the
    others leave its route open: hooks and identity vars are resolved over the
    whole index rather than the authorized set, credential auto-authorization
    walks the whole index too, and the proxy's allowlist is every CLI skill.
    All three read ``reach_index``, the index minus withheld skills. The two
    credential splits keep the full index, since they only remove names.

    ``restricted`` is `Reach.restricted`: whether the vault and the broker's grants
    are withheld too. A task limited to approved hosts loses its `external` skills
    and keeps its credentials. None reads any withheld scope as restricted.

    ``turn_author`` is the same derivation's posture (``Reach.author``), handed
    to the proxy's skill CLIs as ``ISTOTA_TURN_AUTHOR``. The ``email`` CLI
    refuses on it.

    ``isolated_browser`` is ``Reach.isolated_browser``, handed to the proxy's
    skill CLIs as ``ISTOTA_BROWSER_PROFILE``: the shared isolated profile, or
    the user's own.

    ``egress_hosts`` is ``Reach.egress_hosts``: not None narrows the CONNECT list
    to the operator's hosts, Nextcloud and those. ``egress_log`` is where a refusal
    is recorded. The CONNECT proxy records hosts only for a limited task, since
    anything else has no host to ask for; a skill CLI gets the path regardless, as
    ``EGRESS_LOG_VAR``, and only ever records a request about the job. A heartbeat
    check passes None and records nothing. Not None also sets ``EGRESS_LIMITED_VAR``
    in the proxy's snapshot, for the verb rules, and with ``send_mail_policy``
    (``Reach.send_mail_policy``) ``SEND_MAIL_POLICY_VAR`` beside it, so the email
    CLI's mail follows the user's setting rather than being held whole.

    ``granted_hosts`` is ``Reach.granted_hosts``: with ``egress_hosts`` None, an open
    job's own grants or the hosts approved for the user's chats, added to the default
    CONNECT list under the same operator check a limited task's get. Ignored on a
    limited task, whose grants are the limit.

    ``mail_trigger`` is ``Reach.mail_trigger``: on a job's correspondent posture the
    message it is bound to, handed to the proxy's skill CLIs as JSON in
    ``mail.job_posture.TRIGGER_VAR``, never the model's env. Absent otherwise.
    ``posture_gmail`` (``Reach.posture_gmail``) sets ``GMAIL_GRANTED_VAR`` beside
    it, which the proxy's Gmail channel reads in place of the withheld set.

    ``group_ids`` is the task's resolved group set
    (``room_scopes.task_group_ids``), handed to the proxy's skill CLIs as
    ``ISTOTA_TASK_GROUPS`` for the ``kv --group`` gate (multiplayer D21).

    ``site_rules`` are the sites an admin allowed or blocked for this user
    (``executor.task_site_rules``). Required, so that a caller cannot leave the blocks out.
    The network proxy and the checkpoint each hold them.

    ``record_traffic`` false makes no outbound checkpoint: a heartbeat check has no
    task row, so there is nothing a record could hang on.

    Raises whatever ``dispatch_setup_env_hooks`` and
    ``resolve_sandbox_cache_dir`` raise, as the inline block did. Nothing here
    is entered, started or bound, so a raise leaks nothing.
    """
    vault_withheld = bool(withheld_scopes) if restricted is None else restricted
    from istota.executor import (
        HOOK_PATH_PREPEND_KEY,
        SANDBOX_CACHE_NPM,
        SANDBOX_CACHE_UV,
        SKILL_DAEMON_CREDENTIAL_VARS,
        SKILL_MODEL_CALLERS,
        _build_network_allowlist,
        _egress_grants_in_force,
        _network_private_hosts,
        _split_credential_env,
        attachments_dir,
        build_clean_env,
        derive_authorized_skills,
        derive_credential_set,
        derive_lookup_allowlist,
        derive_proxy_only_set,
        derive_skill_credential_map,
        effective_sandboxing,
        native_fs_confinement_active,
        resolve_sandbox_cache_dir,
        skill_cli_tls_env,
        skill_model_credentials,
        skill_model_reachability,
    )
    from istota.llm.providers import (
        model_caller_env,
        model_caller_provider,
        process_cli_auth,
        strip_model_credentials,
    )

    developer = developer_scope(config, conn, task.user_id, withheld_scopes)
    # From here on `config.developer` holds the user's own Git accounts, for every
    # reader below. Only the private address rule asks what the operator wrote.
    accounts = {} if developer is None else load_accounts(config, developer.owner, connection=conn)
    identity = None if developer is None else commit_identity(config, developer.owner, connection=conn)
    operator_config, config = config, with_forge_accounts(config, accounts)
    cli_mode = process_cli_auth(config)
    env = build_clean_env(config)
    env.update({
        "ISTOTA_TASK_ID": str(task.id),
        # `tasks transcript` reads this to decide which log is the one being
        # written right now. The row it used to read that from is bumped by
        # the liveness reaper underneath a worker the reaper wrongly
        # believes is dead, which handed that worker its own live
        # transcript (ISSUE-377). Withheld from the model — see
        # `_EXECUTOR_PROXY_ONLY_VARS`.
        "ISTOTA_TASK_ATTEMPT": str(task_attempt),
        "ISTOTA_USER_ID": task.user_id,
        "ISTOTA_BOT_DIR_NAME": config.bot_dir_name,
        "ISTOTA_CONVERSATION_TOKEN": task.conversation_token or "",
        "ISTOTA_DEFERRED_DIR": str(user_temp_dir),
        ATTACHMENTS_DIR_VAR: str(attachments_dir(control_dir)),
        "ISTOTA_EXPERIMENTAL_FEATURES": ",".join(config.experimental.features),
    })
    env.pop(USER_TZ_VAR, None)
    env.update(user_timezone_env(config, task, conn=conn))

    # Both names carry the real workspace root for everyone. Every
    # consumer (the memory / memory_search skill CLIs, the schedules /
    # reminders skill docs) builds paths as `$NEXTCLOUD_MOUNT_PATH/Users/
    # <uid>/…`, so a "scoped" non-admin value (real/Users/<uid>) doubled the
    # Users/<uid> segment — a non-admin's USER.md write then landed at
    # real/Users/<uid>/Users/<uid>/… , a phantom path the auto-loader never
    # reads back (silent memory loss). Per-user filesystem isolation is
    # enforced by the bwrap bind (build_bwrap_cmd binds only the user's own
    # Users/<uid> dir, for admin and non-admin alike) and the CLIs self-scope
    # by ISTOTA_USER_ID, so the real root is safe here; the prompt still
    # shows non-admins their scoped path.
    workspace_path = str(config.workspace_path) if config.workspace_path else ""
    env["ISTOTA_WORKSPACE_PATH"] = workspace_path
    env["NEXTCLOUD_MOUNT_PATH"] = workspace_path
    # Set for every user, admin or not, and then split out of Claude's env
    # into the proxy's below. It used to be admin-gated, which was never a
    # real boundary — the path is fixed and derivable from
    # ISTOTA_CONFIG_PATH — while it *did* break every framework-DB skill CLI
    # for non-admins (`tasks status`, `memory_search`, `kv` reads all
    # self-scope by ISTOTA_USER_ID and returned an error instead of that
    # user's own rows). The boundary is the SQL, plus the fact that the file
    # is not in the sandbox at all.
    if config.db_path:
        env["ISTOTA_DB_PATH"] = str(config.db_path)

    # Browser container credentials
    if config.browser.enabled:
        env["BROWSER_API_URL"] = config.browser.api_url
        env["BROWSER_VNC_URL"] = config.browser.vnc_url

    # Devbox: the agent's persistent dev container. The skill CLI speaks the
    # exec transport to a server inside it, every verb `reset` included.
    #
    # No socket path is exported, and that is load-bearing rather than
    # tidiness (ISSUE-284, and Design 5 of the devbox transport). This
    # environment is the *model's*, so a path named here is a path the model
    # can replace: `ISTOTA_DEVBOX_EXEC_SOCKET=/tmp/mine` would buy an `ok`
    # acknowledgement and a fabricated exit 0 from a socket the model wrote.
    # The CLI reads its socket from the config file instead, in a host-side
    # process the model cannot reach.
    #
    # `ISTOTA_DEVBOX_EXEC_TIMEOUT` went with the 300-second default it
    # carried: the transport imposes no timeout, the task's own budget
    # governs, and a caller wanting a kill passes `--timeout`.
    from istota.config import user_has_devbox

    if user_has_devbox(config, task.user_id) and "devbox" not in withheld_scopes:
        env["ISTOTA_DEVBOX_CONTAINER"] = (
            f"{config.devbox.container_prefix}{task.user_id}"
        )
        env["ISTOTA_DEVBOX_MAX_OUTPUT_BYTES"] = str(
            config.devbox.max_output_bytes
        )

    # Declarative env vars from skill manifests
    from istota.skills._env import (
        EnvContext,
        build_identity_env,
        build_skill_env,
        dispatch_setup_env_hooks,
    )
    env_ctx = EnvContext(
        config=config,
        task=task,
        user_resources=user_resources,
        user_config=user_config,
        user_temp_dir=Path(user_temp_dir),
        is_admin=is_admin,
        discovered_calendars=list(discovered_calendars or []),
        developer=developer,
        commit_identity=identity,
    )
    # Phase 3: resolve manifest env vars for ``authorized_skills`` —
    # the union of selected skills and skills auto-authorized via
    # credential presence. ``derive_authorized_skills`` walks each
    # skill's sensitive specs with ``fallbacks_disabled=True`` so
    # operator-set EnvironmentFile fallbacks cannot fan out to per-
    # user auto-authorization. Resolution itself (below) honors
    # fallbacks for the value path.
    # setup_env hooks self-gate; the dispatcher iterates the full
    # skill_index regardless of the argument it's given. Dispatched
    # *before* authorization because a hook-sourced credential is the
    # only auto-auth signal a ``source="setup_env"`` skill has.
    reach_index = {
        name: meta for name, meta in skill_index.items()
        if name not in withheld_scopes
    }
    hook_env = dispatch_setup_env_hooks(
        selected_skills, skill_index, env_ctx, withheld=withheld_scopes,
    )
    authorized_skills = derive_authorized_skills(
        [s for s in selected_skills if s not in withheld_scopes],
        reach_index, env_ctx, hook_env=hook_env,
    )
    # By the scope and not by a token: the registries, the forge hosts and the
    # devbox socket come with this skill, and a user may develop without a token.
    if developer is None:
        authorized_skills = [s for s in authorized_skills if s != "developer"]
    elif "developer" in reach_index:
        authorized_skills = sorted({*authorized_skills, "developer"})
    skill_env = build_skill_env(authorized_skills, reach_index, env_ctx)
    # A menu-loaded skill (the model self-selects it at runtime via
    # ``skills show``) is neither eagerly selected nor credential-
    # authorized, so the call above skips it. Its pure-identity vars
    # (``source="user_id"``, e.g. ``MONEY_USER`` / ``FEEDS_USER``) are
    # non-sensitive and required for the skill to run at all — resolve
    # those over the full index so the proxied CLI isn't missing them
    # ("MONEY_USER not set"). Config/secret-derived vars stay gated on
    # ``authorized_skills`` (env minimisation for the untrusted model).
    for k, v in build_identity_env(reach_index, env_ctx).items():
        skill_env.setdefault(k, v)
    # Declarative env vars don't override hardcoded ones
    for k, v in skill_env.items():
        if k not in env:
            env[k] = v
    for k, v in hook_env.items():
        if k == HOOK_PATH_PREPEND_KEY:
            # Never merged into ``env``: see the application site below.
            continue
        if k not in env:
            env[k] = v
    # After the last merge, before the proxy split: whatever a manifest or a
    # hook put under a model credential name goes, and nothing comes back. No
    # task env carries the CLI's credential (cli-brain-tools part 2, Stage 5):
    # the CLI gets it from its own env builder. The hook and manifest filters
    # are the first line; this is the guarantee.
    env = strip_model_credentials(env)

    # Before the proxies, which ask it. Its socket is bound into no sandbox.
    checkpoint = None
    checkpoint_sock = Path(tempfile.gettempdir()) / f"istota-out-{os.getpid()}-{task.id}.sock"
    if record_traffic:
        policy = url_policy.for_task(config, task, limited=egress_hosts is not None)
        checkpoint = Checkpoint(
            config, task, socket_path=checkpoint_sock, policy=policy,
            hold_seconds=url_policy.hold_seconds(config, policy),
            # Never the allows: they are grants, and nothing else here reads them.
            site_rules=SiteRules(blocked=site_rules.blocked),
        )

    # Credential isolation via skill proxy: strip secrets from Claude's env
    # and run skill CLIs through a Unix socket proxy that injects them.
    _proxy_ctx = None
    _proxy_sock = None
    _shim_dir: Path | None = None
    # Third bucket alongside credentials and the clean env: non-secret
    # values (database paths) that belong to the host-side CLI and not to
    # the model. Split *outside* the proxy branch — an operator who turns
    # the proxy off has made skill CLIs unreachable, not made it acceptable
    # to hand the model a path to every user's data.
    proxy_only_env, env = _split_credential_env(
        env, derive_proxy_only_set(skill_index),
    )
    credential_env: dict[str, str] = {}
    if config.security.skill_proxy_enabled:
        from .skill_proxy import SkillProxy, effective_client_wait
        # Phase 3: credential set is derived from the loaded skill
        # index; no hand-maintained constant. Same for the per-skill
        # credential map and the lookup-endpoint allowlist.
        credential_set = derive_credential_set(skill_index)
        credential_env, env = _split_credential_env(env, credential_set)
        # Started unconditionally. This used to be gated on
        # ``if credential_env:``, so a task whose authorized skills declared
        # no secret got no socket — and `istota-skill` then silently fell
        # back to running the skill module *inside* the sandbox, which is
        # the one place it must never run. On a Nextcloud deployment
        # NC_PASS made the gate true nearly always, so the fallback was
        # rare rather than absent; that is a property of the configuration,
        # not an invariant.
        #
        # Use /tmp for the socket path to stay within the AF_UNIX length
        # limit (~104 chars). build_bwrap_cmd() bind-mounts this file into
        # the sandbox. PID is included so concurrent processes (xdist test
        # workers, parallel scheduler instances on the same host) don't race
        # on the same path — task.id alone collides when each process has
        # its own DB.
        _proxy_sock = Path(tempfile.gettempdir()) / f"istota-proxy-{os.getpid()}-{task.id}.sock"
        env["ISTOTA_SKILL_PROXY_SOCK"] = str(_proxy_sock)
        # Informational: the client arms its socket at this before it sends,
        # and cannot read a config from inside the sandbox. The proxy's own
        # ceiling comes from the config field below, never from this export —
        # a model that rewrites its copy shortens or lengthens only its own
        # patience (ISSUE-450). Exported through the proxy's own coercion so
        # both ends derive the same wait from one rule: a raw `str()` of a
        # value the loader never coerced (a float set programmatically) is
        # junk to the client's strict parse, which would leave the proxy
        # honouring a longer wait than the client arms.
        env["ISTOTA_SKILL_CLIENT_WAIT"] = str(
            effective_client_wait(config.security.skill_client_wait_seconds)
        )
        allowed_creds = derive_lookup_allowlist(
            authorized_skills, skill_index,
        )
        skill_cred_map = derive_skill_credential_map(
            authorized_skills, skill_index,
        )
        from istota.rooms.scopes import INCOGNITO_DISABLED_SKILLS
        cli_skills = frozenset(
            name for name, meta in reach_index.items()
            if meta.cli and not (task.incognito and name in INCOGNITO_DISABLED_SKILLS)
        )
        # One package per name the proxy may run; it refuses a name missing here.
        from istota.skills._loader import resolve_skill_module
        from istota.skills._types import is_plugin
        skill_modules = {name: resolve_skill_module(name, reach_index) for name in cli_skills}
        # Spawned with no private credential channel.
        plugin_skills = frozenset(name for name in cli_skills if is_plugin(reach_index[name]))
        logger.info(
            "proxy_authorization task_id=%d selected=%d authorized=%d "
            "selected_skills=%s authorized_skills=%s",
            task.id, len(selected_skills), len(authorized_skills),
            ",".join(sorted(selected_skills)),
            ",".join(authorized_skills),
        )
        # Snapshot, not the live dict: ``env`` picks up ISTOTA_SANDBOXED
        # below, and the proxy runs skills on the host where that would be
        # a lie. Everything else the CLIs rely on rides along — notably
        # ISTOTA_DEFERRED_DIR, whose absence is what makes a deferring skill
        # take its direct-write fallback instead.
        #
        # Minus the Claude runtime credential, which is the second route
        # ISSUE-390 had to close and the less obvious one. The token is
        # declared in no skill manifest, so neither `derive_credential_set`
        # nor `derive_proxy_only_set` takes it out of this snapshot, and the
        # model reaches every host-side skill CLI through the same Bash tool
        # the strips in `NativeBrain` just cleaned — and unlike a tool
        # subprocess these run *unsandboxed as the daemon user*, which is the
        # reason to be strict rather than a reason to relax.
        proxy_base_env = without_claude_runtime_env(
            {**env, **proxy_only_env}
        )
        # Plus where this host's TLS trust store is (ISSUE-410).
        # `build_clean_env` is an allowlist carrying none of those names, so a
        # host-side skill CLI on a deployment with a private CA had no way to
        # know it existed and failed at the handshake. Shared with every such
        # CLI because a trust store path can only *add* a CA — it redirects
        # nothing and carries no credential, so a skill with no use for it is
        # unaffected. The proxy triple is the opposite on both counts and is
        # scoped below instead; `SKILL_CLI_TLS_VARS` carries that reasoning.
        #
        # `credential_env` is passed too, so a name a manifest declared
        # `sensitive` — which the split just *moved* out of `env` — is not
        # read back out of the daemon's environment and handed to every CLI.
        proxy_base_env.update(
            skill_cli_tls_env(proxy_base_env, credential_env)
        )
        # For `memory_search reindex`, which leaves the files alone where
        # nothing says what is mounted (`storage.workspace_mount_problem`).
        proxy_base_env.update(mount_env())
        # What a shared room withholds, for the host-path allowlist: with
        # `files` withheld a skill CLI's roots drop the user's workspace, as the
        # sandbox's binds do. Only here, never in the model's env.
        if withheld_scopes:
            from istota.sandbox.host_paths import WITHHELD_SCOPES_VAR
            proxy_base_env[WITHHELD_SCOPES_VAR] = ",".join(sorted(withheld_scopes))
        from istota.sandbox.host_paths import TURN_AUTHOR_VAR
        proxy_base_env[TURN_AUTHOR_VAR] = turn_author
        from istota.browser.owner import BROWSER_PROFILE_VAR, ISOLATED_PROFILE
        proxy_base_env[BROWSER_PROFILE_VAR] = ISOLATED_PROFILE if isolated_browser else task.user_id
        from istota.lib.egress_log import EGRESS_LIMITED_VAR, EGRESS_LOG_VAR, SEND_MAIL_POLICY_VAR
        if egress_log is not None:
            proxy_base_env[EGRESS_LOG_VAR] = str(egress_log)
        if checkpoint is not None:
            proxy_base_env[SOCKET_VAR] = str(checkpoint_sock)
            proxy_base_env[HOLD_VAR] = str(checkpoint.hold_seconds)
        if egress_hosts is not None:
            proxy_base_env[EGRESS_LIMITED_VAR] = "1"
        else:
            proxy_base_env.pop(EGRESS_LIMITED_VAR, None)
        if egress_hosts is not None and send_mail_policy:
            proxy_base_env[SEND_MAIL_POLICY_VAR] = "1"
        else:
            proxy_base_env.pop(SEND_MAIL_POLICY_VAR, None)
        from istota.mail.job_posture import GMAIL_GRANTED_VAR, TRIGGER_VAR, trigger_env_value
        if mail_trigger is not None:
            proxy_base_env[TRIGGER_VAR] = trigger_env_value(dict(mail_trigger))
        else:
            proxy_base_env.pop(TRIGGER_VAR, None)
        if mail_trigger is not None and posture_gmail:
            proxy_base_env[GMAIL_GRANTED_VAR] = "1"
        else:
            proxy_base_env.pop(GMAIL_GRANTED_VAR, None)
        if group_ids:
            from istota.groups.system import task_read_only_groups
            from istota.sandbox.host_paths import READ_ONLY_GROUPS_VAR, TASK_GROUPS_VAR
            proxy_base_env[TASK_GROUPS_VAR] = ",".join(sorted(group_ids))
            proxy_base_env[READ_ONLY_GROUPS_VAR] = ",".join(sorted(
                task_read_only_groups(config, task.user_id, group_ids)))
        # A wake's assignment, so the CLI can default its argument. A
        # convenience only: the CLI checks it against the task row.
        if task.source_type == "assignment" and task.assignment_id is not None:
            from istota.assignments.caller import ASSIGNMENT_ID_VAR
            proxy_base_env[ASSIGNMENT_ID_VAR] = str(task.assignment_id)
        # Which arr apps the daemon holds a key for, names only: every skill
        # CLI loads the config, and only servarr's gets the keys (#771, #772).
        from istota.config import servarr_daemon_keyed_env
        proxy_base_env.update(servarr_daemon_keyed_env(os.environ))
        # One skill CLI is itself a model caller, and the strip above left it
        # unauthenticated: `code_review` spawns the `claude` binary per
        # reviewer, so from ISSUE-390 every review came back `review_failed`
        # on a deployment where that token is the only credential there is.
        # `model_caller_env` is its copy, built from config: the mode, the CLI
        # credential for it and the key of the provider it calls (the user's
        # own when they have one). A copy rather than a third
        # `_split_credential_env`, since the task's own CLI brain needs the
        # same credential.
        #
        # Injection only, never lookup: the map scopes a value to one skill's
        # subprocess, while `allowed_credentials` — which this deliberately
        # does not touch — is a union any holder of the socket can fetch from,
        # the model included. `derive_lookup_allowlist` refuses every model
        # credential name, so the two do not depend on each other's ordering.
        caller_provider, cli_reviewer = model_caller_provider(config)
        model_creds = model_caller_env(
            config, cli_mode, caller_provider, task.user_id, cli_reviewer=cli_reviewer,
        )
        # And how to *reach* the provider, scoped the same way (ISSUE-410).
        # Not in `proxy_base_env` with the TLS names above, because a proxy
        # URL redirects traffic rather than merely sitting unread: `browse`
        # calls `BROWSER_API_URL` — loopback by default — over an httpx client
        # with `trust_env=True`, which honours `HTTP_PROXY` and does not
        # exempt loopback, so sharing the daemon's egress proxy would send an
        # internal call at it. It can also carry basic-auth userinfo, and a
        # skill CLI's stderr goes back to the model verbatim.
        model_reach = skill_model_reachability(proxy_base_env, credential_env)
        # One dict from here down because the injection is identical; they are
        # built apart because the empty-value rule differs, and named apart
        # because `scoped_for_model` is not all credentials any more.
        scoped_for_model = {**model_creds, **model_reach}
        if scoped_for_model:
            credential_env.update(scoped_for_model)
            # Gated on `cli_skills`, as the daemon-credential copy below is:
            # the manifest declares no credential, so a menu pick never
            # authorizes the skill, and `cli_skills` is what the proxy runs.
            for skill_name in SKILL_MODEL_CALLERS & cli_skills:
                skill_cred_map.setdefault(skill_name, set()).update(
                    scoped_for_model
                )
        # The same copy for a skill whose CLI needs an operator credential
        # that only the daemon's environment holds (the servarr keys, from
        # stack secret files). Gated on `cli_skills` rather than
        # `authorized_skills`: such a skill declares no manifest credential,
        # so a menu pick never authorizes it, and `cli_skills` is what the
        # proxy will run for this task, reach gates applied.
        for skill_name, names in SKILL_DAEMON_CREDENTIAL_VARS.items():
            if skill_name not in cli_skills:
                continue
            daemon_creds = skill_model_credentials(os.environ, names=names)
            if daemon_creds:
                credential_env.update(daemon_creds)
                skill_cred_map.setdefault(skill_name, set()).update(daemon_creds)
        # The user's shared-credential namespace, resolved once here and held
        # by the proxy, which serves it by name over the socket it already
        # owns. **Nothing goes into any environment** — not the model's, not
        # `proxy_base_env`, not a skill subprocess's — which is the whole
        # reason the values are fetched rather than exported.
        #
        # Empty where the user has no vault, which is every user by default;
        # the feature is then absent rather than refused differently.
        # A shared room serves none of them: every name in it is a credential
        # of the sender's that no grant covers.
        vault_credentials = (
            {} if vault_withheld else _vault_credentials(config, task.user_id)
        )
        _proxy_ctx = SkillProxy(
            _proxy_sock, credential_env, proxy_base_env,
            timeout=config.security.skill_proxy_timeout,
            skill_timeouts=config.security.skill_proxy_timeouts,
            client_wait_seconds=config.security.skill_client_wait_seconds,
            allowed_credentials=allowed_creds,
            skill_credential_map=skill_cred_map,
            allowed_skills=cli_skills,
            skill_modules=skill_modules,
            plugin_skills=plugin_skills,
            authorized_skills=frozenset(authorized_skills),
            egress_withheld=egress_withheld,
            egress_subject=egress_subject,
            task_id=task.id,
            vault_credentials=vault_credentials,
            vault_fetch_limit=config.security.vault_fetch_limit_per_task,
            max_connections=config.security.skill_proxy_max_connections,
            max_concurrent_skills=config.security.skill_proxy_max_concurrent,
            max_output_bytes=config.security.skill_proxy_max_output_mb * 1024 * 1024,
            vault_write_limit=(
                0 if vault_withheld else config.security.vault_writes_per_task
            ),
            alias_mint_limit=config.security.alias_mints_per_task,
            config=config,
            user_id=task.user_id,
            checkpoint=checkpoint,
        )
        # The program that reaches that socket, written whether or not the
        # namespace has anything in it: writing it is cheaper than deciding not
        # to, and its verbs answer honestly against an empty namespace. With
        # the proxy off it is not written at all, and a leftover copy from an
        # earlier task exits 2 for want of a socket path.
        _shim_dir = _write_credential_shim(Path(user_temp_dir))

    # Marks the env as one that will run under bwrap, so `istota-skill`
    # refuses to execute a skill module in-process rather than silently
    # doing it against databases that aren't there. Set after the proxy's
    # base env is snapshotted (the proxy runs skills on the host, where the
    # marker would be a lie), and only when the sandbox is really in
    # effect — on macOS / a container without CAP_SYS_ADMIN,
    # build_bwrap_cmd returns the command unwrapped.
    #
    # Gated on the proxy too. The marker means "the socket is how you run a
    # skill"; with the proxy off there is no socket, and setting it anyway
    # would turn a supported (if now discouraged) configuration into one
    # where every skill CLI fails — including the many that never open a
    # database. That combination gets a loud warning at config load instead.
    if config.security.skill_proxy_enabled and effective_sandboxing(config):
        env["ISTOTA_SANDBOXED"] = "1"

    # Package-manager caches, pointed at the disk-backed directory
    # `build_bwrap_cmd` binds RW from the same predicate (ISSUE-305).
    #
    # Here, not in `build_clean_env`, for two reasons. `proxy_base_env` was
    # snapshotted above and is what SkillProxy hands every host-side skill
    # CLI — a process running unsandboxed as the daemon user, which has no
    # business resolving a cache out of a directory the model can write;
    # that is the confused-deputy shape the ISTOTA_PATH_PREPEND comment
    # below spells out. And the cache is per user, which needs the task.
    #
    # Gated on effective sandboxing, matching the bind exactly: without
    # bwrap there is no root tmpfs and nothing to move off it.
    if native_fs_confinement_active(config):
        _cache_dir = resolve_sandbox_cache_dir(
            config, task.user_id, developer=developer,
        )
        if _cache_dir is not None:
            env["UV_CACHE_DIR"] = str(_cache_dir / SANDBOX_CACHE_UV)
            env["XDG_CACHE_HOME"] = str(_cache_dir)
            # npm on Linux uses ~/.npm and ignores XDG, so XDG_CACHE_HOME
            # alone would leave it in RAM. Inert until ISSUE-304 opens the
            # registry, and one line now rather than a rediscovery later.
            env["npm_config_cache"] = str(_cache_dir / SANDBOX_CACHE_NPM)
            # HF_HOME defaults to $XDG_CACHE_HOME/huggingface, so moving XDG
            # would silently orphan the read-only `~/.cache/huggingface`
            # bind — a pre-warmed model cache every task would re-download.
            # Pin it back where the bind is.
            env["HF_HOME"] = str(
                Path(os.environ.get("HOME", "/tmp")) / ".cache" / "huggingface"
            )

    # Broker consumers never receive a raw forge token, even when the skill
    # proxy is disabled. A missing network proxy must not restore raw values.
    if config.security.credential_broker.enabled:
        for forge in FORGES:
            env.pop(f"{forge.name.upper()}_TOKEN", None)

    if config.db_path and Path(config.db_path).is_file():
        from istota import db
        from istota.credentials.broker.bindings import sync_forge_bindings
        from istota.credentials.broker.grants import (
            ensure_credential_grants, grant_readable_existing, grant_what_exists,
        )
        # A caller holding a write transaction (execute_task_interactive) would
        # deadlock a second connection's BEGIN IMMEDIATE, so join it instead.
        with db.get_db_if_present(config.db_path, conn) as c:
            if c is None:
                raise RuntimeError("the framework database went away")
            began = not c.in_transaction
            if began:
                c.execute("BEGIN IMMEDIATE")
            # Bindings are per user and shared by every task, so they follow the
            # accounts the user has now and not the ones this task holds. A task
            # that withholds `developer` is kept out by the snapshot (`_withheld`),
            # not by deleting the rows a concurrent task of this user reads.
            sync_forge_bindings(c, task.user_id, user_developer(c, operator_config, task.user_id))
            # Grants were never consulted with the broker off, so an install
            # turning it on has none. Granting what exists once, as the
            # settings action does, keeps every bound entry usable on its
            # hosts; a declined entry stays ungranted.
            if config.security.credential_broker.enabled:
                grant_what_exists(c, task.user_id)
                grant_readable_existing(c, task.user_id)
            ensure_credential_grants(
                c, task.id, task.user_id,
                withheld_scopes=withheld_scopes if vault_withheld else frozenset(),
            )
            if began and c is conn:
                c.commit()

    # PATH entries contributed by setup_env hooks — today the developer
    # skill's directory in .developer, so the model can type `gh` and reach the
    # wrapper rather than the real binary.
    #
    # Applied *here*, after the proxy's base env was snapshotted above, and
    # never merged into ``env`` by the hook loop. That ordering is the
    # whole point and must not be tidied away:
    #
    #   ``proxy_base_env`` is what SkillProxy hands every host-side skill
    #   CLI, which runs outside bwrap as the daemon user. Some of those
    #   resolve a binary by bare name — google_workspace does
    #   ``os.execvp("gws", …)``, devbox does ``shutil.which("docker")``.
    #   A task-temp directory on that PATH would therefore be a host-side
    #   code-execution path, wide open to whatever the model can write
    #   into it. The sandbox re-binds .developer read-only precisely to
    #   stop that, but relying on a bind to contain a PATH entry that
    #   never needed to be there is the wrong way round.
    #
    # ``build_claude_env`` already set PATH, so a hook returning "PATH"
    # would be silently dropped by the ``if k not in env`` merge; this
    # reserved key is the explicit alternative. It is consumed here and
    # never reaches the model.
    # The credential shim's directory goes on first, so the hook's entries
    # below end up *ahead* of it — the forge wrappers' first, so they
    # win any collision, which is the rule the hook already states for its own
    # two entries. Both directories are re-bound read-only inside the sandbox
    # now (`sandbox_plan`'s `developer_dir` and `credential_shim_dir`), so the
    # ordering no longer decides whether a task can shadow a wrapper; it is
    # kept because a stated order beats a coincidental one, and because the
    # unsandboxed shapes bind neither.
    #
    # `env` is the model's, and `proxy_base_env` is the *host-side* skill CLIs',
    # running unsandboxed as the daemon user — a directory under the task's own
    # temp dir on their PATH is a code-execution path no bind contains. Both
    # prepends happen after that snapshot was taken, which is what keeps the
    # two apart.
    if _shim_dir is not None:
        env["PATH"] = os.pathsep.join([str(_shim_dir), env["PATH"]])

    _path_prepend = hook_env.get(HOOK_PATH_PREPEND_KEY, "")
    if _path_prepend:
        _entries = [p for p in _path_prepend.split(os.pathsep) if p]
        if _entries:
            env["PATH"] = os.pathsep.join([*_entries, env["PATH"]])

    # Network isolation via CONNECT proxy: outbound traffic restricted
    # to an allowlist of host:port pairs via --unshare-net + proxy.
    _net_proxy_ctx = None
    _net_proxy_sock = None
    if config.security.network.enabled and config.security.sandbox_enabled:
        from .network_proxy import NetworkProxy, write_bridge_script

        if egress_hosts is not None:
            grants_in_force, private_grants = _egress_grants_in_force(
                config, task.user_id, egress_hosts, conn,
            )
            allowed_hosts = _build_network_allowlist(
                config, authorized_skills, egress_hosts=grants_in_force,
            )
        else:
            open_grants: frozenset[str] | None = None
            private_grants = frozenset()
            if granted_hosts:
                open_grants, private_grants = _egress_grants_in_force(
                    config, task.user_id, granted_hosts, conn,
                )
            allowed_hosts = _build_network_allowlist(
                config, authorized_skills, granted_hosts=open_grants or frozenset(),
            )

        # Write bridge script to .developer/ (RO inside sandbox). Beside the
        # tasks' own directories: it is the same for every task.
        dev_dir = Path(user_temp_dir) / DEVELOPER_DIR_NAME
        dev_dir.mkdir(parents=True, exist_ok=True)
        write_bridge_script(dev_dir / "net-bridge")

        _net_proxy_sock = Path(tempfile.gettempdir()) / f"istota-net-{os.getpid()}-{task.id}.sock"
        _net_proxy_ctx = NetworkProxy(
            _net_proxy_sock, allowed_hosts,
            private_hosts=_network_private_hosts(
                operator_config, authorized_skills, egress_hosts=egress_hosts,
                private_grants=private_grants, forge_accounts=accounts,
            ),
            max_connections=config.security.network_proxy_max_connections,
            refusal_log=egress_log if egress_hosts is not None else None,
            checkpoint=checkpoint,
            blocked=site_rules.blocks,
        )

    # Collect extra paths to RO bind-mount into the sandbox.
    #
    # The task control directory is this parameter's production consumer,
    # and it is a *directory* rather than the composed system prompt file
    # it started as. A bind names one exact path and cannot express a
    # filename pattern, so the per-file entry guarded the standing
    # instructions and left `prompt.txt`, the briefing metadata and every
    # prepared image rendition beside it unguarded — each one a thing
    # somebody had to remember into this list by hand.
    #
    # `build_bwrap_cmd` applies these after every other bind, which is what
    # keeps a read-only entry read-only under any bind added later; the
    # `.developer` carve-out established the pattern. The directory is a
    # sibling of `user_temp_dir` rather than a child, so nothing binds over
    # it today either.
    #
    # Emitted under both profiles. Nothing inside a NATIVE namespace opens
    # the system prompt — NativeBrain reads it in the daemon — but both
    # backends put the prepared attachment paths into the prompt's
    # `Attached files:` section, so a model that decides to `Read` one has
    # to find it, and the tool server runs in there.
    #
    # This is half the protection: `Read`, `Write` and `Edit` run through
    # `ToolEnv` and enter no mount namespace on the unsandboxed shapes. The
    # other half is the pair of entries `executor.native_fs_roots` returns,
    # plus the unconditional seed beside them.
    _extra_ro_binds: list[Path] = [control_dir]

    sandbox_env = {}
    if config.security.credential_broker.enabled:
        from istota.credentials.broker.ca import load_or_create_ca, state_directory, write_trust_bundle

        authority = load_or_create_ca(state_directory(config))
        sandbox_env = write_trust_bundle(authority, control_dir / "trust")
        if _net_proxy_ctx is not None:
            from istota.credentials.broker.intercept import Broker
            _net_proxy_ctx.broker = Broker(
                config, task.id, task.user_id, authority, accounts, checkpoint)
        else:
            logger.warning("Credential broker enabled without a network proxy: placeholders cannot authenticate")
        if not effective_sandboxing(config):
            logger.warning("Credential broker enabled without effective sandboxing: values are not contained")

    return TaskRuntime(
        env=env,
        sandbox_env=sandbox_env,
        proxy_ctx=_proxy_ctx,
        proxy_sock=_proxy_sock,
        net_proxy_ctx=_net_proxy_ctx,
        net_proxy_sock=_net_proxy_sock,
        extra_ro_binds=_extra_ro_binds,
        authorized_skills=frozenset(authorized_skills),
        developer=developer,
        checkpoint=checkpoint,
    )
