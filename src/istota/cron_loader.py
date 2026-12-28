"""Load scheduled job definitions from CRON.md files and sync to DB."""

import dataclasses
import hashlib
import json
import logging
import os
import re
import shlex
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import tomli
from croniter import croniter
from croniter.croniter import CroniterBadDateError

from . import db
from .lib.timezones import is_valid_timezone
from .lib.toml_write import toml_value
from .rooms import egress
from .workspace import text_files
from .workspace.text_files import MemoryMdLocked
from .workspace.writes import open_or_create_dirs as _open_or_create_dirs
from istota.sandbox.host_paths import owner_path_parts
from istota.mail.job_posture import CORRESPONDENT, MAIL_POSTURE_VALUES
from .storage import (
    OWNER_FILE_MAX_BYTES,
    USER_CONFIG_READ_CAP_BYTES,
    get_user_scripts_path,
    read_owner_text,
    validate_conversation_token,
)

# The fence markers (ISSUE-386), and this module is why `toml_fence` states
# its bounds as loosely as it does: a marker that module does not recognise
# is not a parse that fails safely *here*. It is a document with no fence,
# which is `is_template`, and the sync's restore branch then rewrites the
# user's whole CRON.md from the table (`scheduler._sync_cron_files`).
#
# The markers are used directly rather than through
# `toml_fence.find_toml_block` because this is the one caller that has to
# tell "no opener" from "an opener with no closer". Only the first may ever
# reach the fence-less document, and only after the hold guard below has
# ruled out a fence it could not read.
from istota.lib.toml_fence import BACKTICK_RUN_RE as _BACKTICK_RUN_RE
from istota.lib.toml_fence import FENCE_CLOSE_RE as _TOML_FENCE_CLOSE_RE
from istota.lib.toml_fence import FENCE_OPEN_RE as _TOML_FENCE_OPEN_RE

_JOBS_HEADER_RE = re.compile(r"[ \t]*\[\[[ \t]*jobs[ \t]*\]\][ \t]*(#.*)?\r?\n?$")

logger = logging.getLogger("istota.cron_loader")

# Names with this prefix are managed by module integrations (e.g. money) and
# are not subject to CRON.md orphan deletion. Imported by `scheduler` and by
# `commands` (the `!cron` verbs), which have to answer for such a row without
# reaching for the file it is by definition absent from.
_MODULE_JOB_PREFIX = egress.MODULE_JOB_PREFIX

# Effort levels accepted by Claude Code's --effort flag. Loose check — warn,
# don't reject — so a future addition doesn't silently break user CRON.md.
_KNOWN_EFFORT_VALUES = {"low", "medium", "high", "xhigh", "max"}

# Phase 4 — operator CRON.md ``command:`` rows that are pure
# ``istota-skill <name> [args...]`` invocations are equivalent to
# skill-tasks and rewritten on sync to bypass the admin gate. Anything
# with shell metachars, env-var prefix, or non-trivial quoting stays a
# command-task and keeps the admin gate.
_SKILL_CLI_NAME = "istota-skill"
_SHELL_METACHARS = frozenset("|&;<>(){}*?$`\\\n")
# A precheck's skill form is run as a quoted argv, never through the shell's
# expansion, so the glob characters an `email watch` filter needs are literal there.
_PRECHECK_GLOB_CHARS = frozenset("*?")


def _skill_invocation(command: str, *, metachars: frozenset[str]) -> list[str] | None:
    """``[skill_name, *args]`` for a pure ``istota-skill <skill> [args...]``
    invocation, else ``None``."""
    command = command.strip()
    if not command:
        return None
    if any(ch in command for ch in metachars):
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if len(tokens) < 2 or tokens[0] != _SKILL_CLI_NAME:
        return None
    skill_name = tokens[1]
    if not skill_name or not all(c.isalnum() or c == "_" for c in skill_name):
        return None
    return tokens[1:]


def _parse_skill_command(command: str) -> tuple[str, str] | None:
    """If ``command`` is a pure ``istota-skill <skill> [args...]`` invocation,
    return ``(skill_name, skill_args_json)``. Otherwise ``None``.

    "Pure" means: no shell metacharacters, ``istota-skill`` is the head
    token (no env-var prefix like ``MONEY_USER=foo istota-skill ...``),
    and the skill name is a plain identifier.
    """
    tokens = _skill_invocation(command, metachars=_SHELL_METACHARS)
    if tokens is None:
        return None
    return tokens[0], json.dumps(tokens[1:])


def precheck_skill_argv(precheck: str) -> list[str] | None:
    """The argv a precheck's skill form runs, ``["istota-skill", skill, *args]``,
    or ``None`` for a shell precheck.

    The `command:` rule with ``*`` and ``?`` allowed, because the scheduler runs
    this argv quoted (`shlex.join`) and the shell never globs it. Anything else
    the shell would read is still a shell precheck, which is an admin's.
    """
    tokens = _skill_invocation(precheck, metachars=_SHELL_METACHARS - _PRECHECK_GLOB_CHARS)
    if tokens is None:
        return None
    return [_SKILL_CLI_NAME, *tokens]


def _needs_admin(command: str, *, precheck: bool = False) -> bool:
    """Whether running ``command`` as written needs an admin: anything but a pure
    ``istota-skill`` invocation is arbitrary shell."""
    if not command:
        return False
    if precheck:
        return precheck_skill_argv(command) is None
    return _parse_skill_command(command) is None


def _resolve_job_dispatch(fj: "CronJob") -> tuple[str | None, str | None, str | None]:
    """Resolve a CronJob's dispatch shape for the DB row.

    Returns ``(command, skill, skill_args)`` — exactly one of ``command``
    or ``skill`` is set (or all None for prompt-type rows). Operator
    ``command:`` rows that match the pure ``istota-skill ...`` shape are
    promoted to skill-task rows so they bypass the admin gate.
    """
    if not fj.command:
        return None, None, None
    parsed = _parse_skill_command(fj.command)
    if parsed is None:
        return fj.command, None, None
    skill_name, skill_args = parsed
    return None, skill_name, skill_args


def fj_is_disallowed_command(job: "CronJob", is_admin: bool) -> bool:
    """True if a CRON.md job runs shell its non-admin author may not run.

    Pure ``istota-skill <name> [args...]`` invocations are NOT
    command-type — they auto-promote to skill-tasks at sync time, which
    aren't admin-gated. Anything else with ``command:`` set requires
    admin, and so does a ``precheck`` that is not that form.
    """
    if is_admin:
        return False
    return _needs_admin(job.command) or _needs_admin(job.precheck, precheck=True)


def fj_brain_or_none(job: "CronJob", is_admin: bool) -> str | None:
    """A CRON.md job's brain pin, or None where the author may not set one.

    CRON.md is a user file on the mount *and* is written by the model through
    the `schedules` skill, so unlike `rooms.brain` — which only an admin may
    write, through a gated surface — this field is model-writable. A brain kind
    decides which process holds the agent loop, which credentials it carries and
    which `SandboxProfile` is built, so it must not become the one enforcement-
    shaped setting a task can choose for its own next run.

    The field is dropped rather than the job refused: `fj_is_disallowed_command`
    refuses a whole job because the command *is* the job, while a brain pin is
    one field of a job that is otherwise fine.

    This gate answers *who* may pin, and deliberately not *what* they may pin.
    The value is bounded a second time at dispatch, where `resolve_brain_kind`
    refuses a kind absent from `[brain] room_selectable` — the same allowlist
    the room pin is held to, and the reason an operator can shorten that list
    without anything having to rewrite CRON.md. So an admin naming an
    unlisted kind is stored here and falls through there.

    And the claim above is bounded by the deployment: `Config.is_admin` reads
    an empty admins file as "everyone is an admin" on a single-user config,
    so there this drops nothing and the model writes CRON.md too. That is the `fj_is_disallowed_command` precedent rather than something
    new — an arbitrary shell command is already admin-gated the same way — but
    it means the enforcement here is the multi-user deployment's, not a
    universal one.
    """
    if not job.brain:
        return None
    if not is_admin:
        return None
    return job.brain


def fj_provider_or_none(job: "CronJob", is_admin: bool) -> str | None:
    """A CRON.md job's provider, or None where the author may not set one.

    The same rule as ``fj_brain_or_none``, for the same reason and one more:
    the provider decides which key a job's requests are billed to
    (model-catalogue D22). Dropped at sync for a non-admin. Judged again at
    dispatch, where `brain._resolve.effective_provider` runs a provider
    `[brain.native] providers` does not list on native's default instead.
    """
    if not job.provider:
        return None
    if not is_admin:
        return None
    return job.provider


def _split_model(model: str, config, pinned_brain: str, provider: str, is_admin: bool):
    """``(model, provider)`` a job stores for ``model``: an alias or the id
    within its provider, and the provider column, split as a room's are
    (`brain._resolve.select_for_person`). What does not resolve is kept as
    written with ``provider``. Never raises."""
    from .brain import resolve_brain_kind
    from .brain._aliases import split_effort
    from .brain._resolve import ResolveError, select_for_person

    try:
        kind = resolve_brain_kind("scheduled", config.brain, override=pinned_brain or None).kind
        picked = select_for_person(
            model, config, kind=kind, provider=provider or None, is_admin=is_admin,
        )
    except Exception:  # noqa: BLE001 — one job's model must not stop the file
        logger.debug("cron model split failed", exc_info=True)
        return model, provider or None
    if isinstance(picked, ResolveError) or picked.resolution.brain_default:
        return model, provider or None
    typed_effort = split_effort(model)[1]
    stored = picked.model
    if typed_effort and stored:
        stored = f"{stored}:{typed_effort}"
    return stored, picked.provider


def _validate_model(
    name: str, user_id: str, model: str, config=None, pinned_brain: str = "",
    errors: list[str] | None = None, provider: str = "",
) -> bool:
    """Whether the job keeps its ``model``; warns on a suspicious one.

    The job's owner chooses, so the rule is a person's (D9): an admin may
    name any model and an unresolvable one is only warned about, as before,
    since the brain sends it as written. A non-admin's model must resolve
    to an alias or to a model in ``[models] enabled`` that the job's brain
    runs; otherwise the field is dropped, like a non-admin's ``brain``, and
    the job runs on the brain's default. No patterns in a file (D10).

    Select the scheduled brain's namespace without constructing its runtime
    client. A malformed endpoint must not abort loading the whole CRON.md file.
    """
    from .brain import BrainConfig, resolve_brain_kind

    if any(c.isspace() for c in model):
        logger.warning(
            "Job '%s' (user %s): model %r contains whitespace — likely a typo",
            name, user_id, model,
        )
        return True

    brain_config = config.brain if config is not None else BrainConfig()
    resolved_config = resolve_brain_kind(
        "scheduled", brain_config, override=pinned_brain or None,
    )
    is_admin = config is None or config.is_admin(user_id)
    if config is not None:
        from .brain._resolve import ResolveError, describe_resolve_error, select_for_person

        try:
            resolved = select_for_person(
                model, config, kind=resolved_config.kind, provider=provider or None,
                is_admin=is_admin,
            )
        except Exception:  # noqa: BLE001 — one job's model must not stop the file
            logger.debug("cron model resolution failed", exc_info=True)
            resolved = None
        if isinstance(resolved, ResolveError) and not is_admin:
            reason = describe_resolve_error(resolved)
            logger.warning(
                "Job '%s' (user %s): dropping model %r: %s", name, user_id, model, reason,
            )
            if errors is not None:
                errors.append(
                    f"Job '{name}': model {model!r} is not one you can pick ({reason}); "
                    "the job runs on the default model"
                )
            return False
        if resolved is not None and not isinstance(resolved, ResolveError):
            return True

    if resolved_config.kind == "native":
        from .brain.native import NativeBrain

        valid = NativeBrain.is_valid_model_reference(model)
    else:
        from .brain.claude_code import ClaudeCodeBrain

        valid = ClaudeCodeBrain().is_valid_model_reference(model)
    if valid:
        return True

    logger.warning(
        "Job '%s' (user %s): invalid model reference %r for %s — likely a typo",
        name, user_id, model, resolved_config.kind,
    )
    return True


def _validate_effort(name: str, user_id: str, effort: str) -> None:
    """Warn when effort isn't in the known set; never reject."""
    if effort not in _KNOWN_EFFORT_VALUES:
        logger.warning(
            "Job '%s' (user %s): effort %r not in known set %s",
            name, user_id, effort, sorted(_KNOWN_EFFORT_VALUES),
        )


def _validate_brain(name: str, user_id: str, brain: str) -> None:
    """Warn on a brain kind nothing can build; never reject.

    The operator's allowlist is not checked here — `cron_loader` has no
    `Config`, and `resolve_brain_kind` refuses an unlisted kind at dispatch
    anyway, which is what lets an operator shorten the list without anything
    having to rewrite CRON.md. `_validate_model`'s docstring records the same
    limitation for the same reason.

    The value is kept either way. Storing a kind nothing recognises is what
    lets `!cron` show the operator what their file actually says, and the
    dispatch layer warns a second time and falls through to the configured
    brain, so the job runs rather than failing.
    """
    from .brain import KNOWN_BRAIN_KINDS

    if brain not in KNOWN_BRAIN_KINDS:
        logger.warning(
            "Job '%s' (user %s): brain %r is not a known brain kind (%s) — "
            "it will be ignored and the job will run the configured brain",
            name, user_id, brain, ", ".join(sorted(KNOWN_BRAIN_KINDS)),
        )


# Leaf surfaces a CRON.md `target` descriptor may name — the surfaces that have
# a registered transport / delivery path today. Aliases (both/all/none) are
# expanded away by parse_output_target before this check, so only real leaves
# appear here. `web` is included: WebTransport is registered and routable, and a
# `target = "web:<token>"` (or bare `web`, which resolves to the user's default
# room) delivers a system message into that room. Surfaces with no transport yet
# (matrix) are intentionally absent so a `target = "matrix:…"` warns instead of
# validating clean and then silently dropping at delivery. Unknown leaves
# warn-and-drop; this is warn-only.
#
# `room` is not a surface at all — it is the meta-destination
# `routing._expand_room_destinations` replaces at resolve time with the room's
# live bindings — and it is here because this check is about what a descriptor
# *delivers*, not about what the registry can name. It was correctly absent
# while the expansion answered nothing for a scheduled job: the warning was the
# only signal anywhere that such a job was broken, so calling it an unknown
# surface was wrong about the cause and right about the outcome. Since
# ISSUE-511 the descriptor delivers, and a working one that warns on every sync
# is worse than no warning at all.
#
# `sms` and `whatsapp` were missing on the same grounds (ISSUE-870): the bare
# descriptor resolves the user's own binding, and it is what `rooms list` and the
# prompt header hand out for a private phone room. `whatsapp:<id>` ignores the
# id for that binding, and a group JID never delivers from a cron job (it is
# answered only from the group's own turns), so that one spelling warns.
# `tests/test_cron_loader.py` holds this set to the surfaces `_resolve_one` names.
_KNOWN_TARGET_SURFACES = frozenset({
    "talk", "email", "sms", "whatsapp", "ntfy", "istota_file", "stream", "web",
    "room",
})

# The known surfaces `_resolve_one` drops when `make_registry` did not register
# their transport, which it does only when the transport is enabled.
_REGISTRY_REQUIRED_TARGET_SURFACES = ("sms", "whatsapp")


def _validate_room_pairing(name: str, user_id: str, target: str, room: str) -> None:
    """Warn when a ``room:`` or ``web:`` target and the job's ``room`` field name different
    rooms; never reject.

    ``room`` is the job's ``conversation_token``, and it is what
    ``transcript_room_for_task`` resolves — so a job that targets a room and
    does not name it here still delivers, and the answer arrives as an
    unsolicited ``role='system'`` note rather than as a turn in the room
    (ISSUE-511). That is a job which half works, and the half that is missing is
    invisible from the file. The skill docs already say to pair them; this is
    what says so when they are not.
    """
    from .transport import parse_output_target

    for dest in parse_output_target(target):
        # Both descriptors carry the canonical room token. Talk channels may
        # instead be binding refs, so comparing them to `room` would warn on
        # correctly paired promoted rooms.
        if dest.surface not in ("room", "web") or not dest.channel:
            continue
        if room.strip() == dest.channel:
            continue
        logger.warning(
            "Job '%s' (user %s): target names room %r but `room` is %s, so the "
            "result will arrive as a standalone note rather than as a turn in "
            "the room. Set room = \"%s\".",
            name, user_id, dest.channel,
            f"{room.strip()!r}" if room.strip() else "unset",
            dest.channel,
        )


def _validate_target(
    name: str, user_id: str, target: str, config=None,
) -> None:
    """Warn when a target descriptor names an unknown surface; never reject.

    The `target` is an output_target descriptor (talk/email/ntfy/both/all/
    talk:<token>/comma lists). Unknown leaves are dropped at delivery, so a typo
    is a warning, not a hard failure (mirrors model/effort handling). With a
    `config`, a known SMS or WhatsApp leaf on a deployment where that transport
    is off warns too, since it is dropped all the same, and so does a WhatsApp
    group JID."""
    from .transport import parse_output_target
    from .transport.registry import make_registry
    from .transport.whatsapp.identity import normalize_group_jid

    registered = None
    for dest in parse_output_target(target):
        if dest.surface not in _KNOWN_TARGET_SURFACES:
            logger.warning(
                "Job '%s' (user %s): target surface %r not recognized; it will "
                "be dropped at delivery",
                name, user_id, dest.surface,
            )
            continue
        if config is not None and dest.surface in _REGISTRY_REQUIRED_TARGET_SURFACES:
            if registered is None:
                registered = set(make_registry(config).names())
            if dest.surface not in registered:
                logger.warning(
                    "Job '%s' (user %s): target surface %r is not enabled on "
                    "this deployment; it will be dropped at delivery",
                    name, user_id, dest.surface,
                )
                continue
        if dest.surface == "whatsapp" and normalize_group_jid(dest.channel):
            logger.warning(
                "Job '%s' (user %s): a scheduled job cannot post into a WhatsApp "
                "group; this target will be dropped at delivery",
                name, user_id,
            )


def _coerce_bool(
    name: str, user_id: str, field: str, value, default: bool,
    errors: list[str] | None = None,
) -> bool:
    """A TOML bool, or the default with a warning. Never rejects the job.

    TOML has a real boolean type, so anything else here is a mistake in the
    file: ``enabled = "false"`` is a truthy string and used to leave the job
    running, which is the opposite of what was written. ``enabled = 1`` is an
    integer and gets the same treatment — TOML would have accepted ``true``.

    Warn-and-default rather than reject, matching how ``model``, ``effort``
    and ``target`` already behave: a typo in ``once`` would otherwise silently
    drop a job the user can see in their own file.
    """
    if isinstance(value, bool):
        return value
    # The value is truncated because this runs on the sync tick, once a
    # minute, for as long as the file says what it says -- and a TOML array
    # or inline table has no bound on its length. The type is what names the
    # mistake; the value is there to find it in the file.
    shown = repr(value)
    if len(shown) > 80:
        shown = shown[:77] + "..."
    logger.warning(
        "Job '%s' (user %s): %s must be a TOML boolean, got %s %s; using %s",
        name, user_id, field, type(value).__name__, shown, default,
    )
    if errors is not None:
        errors.append(
            f"Job '{name}': {field} must be a TOML boolean (true or false), "
            f"got {type(value).__name__} {shown}"
        )
    return default


@dataclass
class CronJob:
    name: str
    cron: str
    # The zone `cron` is read in, as written: empty or `USER_CLOCK` follows the
    # owner's live timezone, anything else is a zone the parser loaded (#976).
    timezone: str = ""
    prompt: str = ""
    command: str = ""
    prompt_file: str = ""  # path relative to mount; resolved to prompt at load time
    target: str = ""  # "talk", "email", or ""
    room: str = ""  # conversation_token
    enabled: bool = True
    silent_unless_action: bool = False
    skip_log_channel: bool = False
    once: bool = False
    model: str = ""  # Per-job Claude model override; empty = use config default
    effort: str = ""  # Per-job effort override (low/medium/high/xhigh/max); empty = use config default
    # Per-job brain kind pin (claude_code / native); empty =
    # resolve from config. Admin-only: `fj_brain_or_none` drops it at sync
    # time for a non-admin author.
    brain: str = ""
    # Per-job provider for a native job (model-catalogue D22); empty = native's
    # default. Admin-only: `fj_provider_or_none` drops it at sync.
    provider: str = ""
    # admin-shared-briefing-blocks: publish this job's result text into shared_kv
    # on success. "<ns>/<key>" or bare "<key>" (→ briefing_shared_blocks). Empty =
    # no publish. Gated on is_shared_kv_writer at write time (admin-only).
    publish_shared_kv: str = ""
    publish_shared_kv_trusted: bool = False
    # "limited", "public" or "full", empty where the file states none. A request and
    # never a grant: the file is model-writable, so past what
    # `[security] scheduled_job_max_unapproved` allows the job runs limited until its
    # owner approves its exact text (`rooms.egress`).
    reach: str = ""
    # Hosts and `skill:` entries this job asks its owner for, in normal form. A
    # request and never a grant, like `reach`: it runs with what it has been given.
    egress: tuple[str, ...] = ()
    # "held" or "policy". A request and never a grant: "policy" asks the owner to
    # let this job's mail follow their Sending mail setting while it runs limited,
    # and until they approve its exact text (`mail:<digest>`) every mail is held.
    # `egress.SEND_MAIL_HELD`; the field above shadows the module name here.
    send_mail: str = "held"
    # A command run as its own task before the prompt: exit 0 runs the prompt with
    # its output, exit 1 skips the run. Only beside `prompt`/`prompt_file`; anything
    # but a pure `istota-skill` invocation is an admin's, like `command`.
    precheck: str = ""
    # How a job answering a connected account's mail runs: '' derives it,
    # "correspondent" runs it restricted, "owner" as an ordinary job
    # (`mail.job_posture`). Means nothing without a precheck.
    mail_posture: str = ""
    # `skill:` entries the owner cannot approve today. Asks for nothing, and the file
    # keeps them, as it keeps a refused `model`.
    egress_kept: tuple[str, ...] = field(default=(), compare=False)
    # Why `reach` or the `egress` list could not be read whole. The job runs with what
    # did read, and the sync takes no approval off it for a typo (#1386).
    reach_problem: str = field(default="", compare=False)
    egress_problem: str = field(default="", compare=False)
    # A `reach` that is not one of the values and an `egress` that did not read whole,
    # as written, so a rewrite of the file for another field keeps the mistake: turned
    # into `limited` or left out, it would read as access the owner took away.
    reach_written: object = field(default="", compare=False)
    egress_written: object = field(default=None, compare=False)
    # Set at parse when the owner may not pick ``model`` (a non-admin naming a
    # model outside `[models] enabled`). The file keeps the field, so a rewrite
    # never deletes what the user wrote; the sync stores no model for it.
    model_refused: bool = field(default=False, compare=False)
    # ``(model, provider)`` the sync stores, set at parse: ``model`` split
    # into an id within its provider and the provider column (D22). None
    # stores ``model`` and ``provider`` as written.
    model_split: tuple | None = field(default=None, compare=False)


USER_CLOCK = "user"
"""A job's `timezone` spelling for the owner's clock, the same as leaving it out."""


def stored_timezone(job: CronJob) -> str | None:
    """What `scheduled_jobs.timezone` holds for `job`: None follows the owner's clock."""
    return None if job.timezone in ("", USER_CLOCK) else job.timezone


def job_timezone_name(stored: str | None, user_timezone: str) -> str:
    """The zone a scheduled job's cron is read in: its own, else its owner's."""
    return stored or user_timezone


@dataclass
class CronDocument:
    """A user's CRON.md, kept whole rather than reduced to its jobs.

    ``load_cron_jobs`` answers "what jobs does this file define" and throws
    the rest away, which loses the two facts a writer needs. It cannot tell an
    **empty** toml fence from a **missing** one — both are ``[]`` — so the
    sync read "the user deleted their last job" and "this is a seeded
    template" as the same event and restored the deleted job from the table
    (ISSUE-369 defect 2). And it keeps no offsets, so every rewrite had to
    regenerate the whole document, discarding whatever prose the user had put
    around the fence.

    ``block`` is the toml source inside the first fence, ``None`` when the
    file has no fence at all. ``block_span`` are its offsets within
    ``content``, which is what the splicing writer replaces.
    ``skipped_entries`` counts the ``[[jobs]]`` tables the parser refused, so
    a caller can tell "this file lists no jobs" from "this file lists jobs
    and none of them are usable" — see :meth:`states_no_jobs`.
    """

    content: str
    block: str | None
    block_span: tuple[int, int] | None
    jobs: list[CronJob]
    skipped_entries: int = 0
    # Jobs whose `prompt_file` the path rule refused (ISSUE-596). The sync
    # deletes their rows even when it otherwise holds, since a pre-fix row
    # can carry another user's text as its prompt.
    refused_names: frozenset[str] = frozenset()
    # Jobs whose `prompt_file` could not be read for now (a mount fault). The
    # orphan sweep leaves their rows, or a passing fault would cost a job what
    # its owner approved for it.
    unread_names: frozenset[str] = frozenset()
    # Name -> why, for the other entries that name a job and do not load. The sync keeps
    # their rows with everything approved for them, and does not run them (#1387).
    held: dict[str, str] = field(default_factory=dict)
    # An entry whose name could not be read, which may be any job the file lacks.
    unnamed: bool = False
    # What the entries in `unread_names` state besides their text, so that access taken
    # out of one still goes.
    unread_jobs: "tuple[CronJob, ...]" = ()
    # What else the owner is told of: `errors` without those of a held entry, and without
    # a `prompt_file` the next sync tries again, whose job goes on running meanwhile.
    owner_errors: tuple[str, ...] = ()
    # Why a job was dropped, a field ignored, or a command job will not run
    # for this author, worded for the user. The sync does not read it; the
    # web editor's validator does (`cron_document_errors`).
    errors: tuple[str, ...] = ()

    @property
    def is_template(self) -> bool:
        """Nothing has authored a job list here yet.

        **The spec assumed this was ``block is None`` and the shipped
        template disagrees.** ``storage.CRON_TEMPLATE`` seeds a fence holding
        five commented-out example lines, so a freshly seeded CRON.md parses
        to zero jobs with ``block`` set — and reading that as "the user
        deleted everything" hands the sync's orphan sweep every row that user
        has. It is not a hypothetical shape: ``ensure_user_directories_v2``
        re-seeds the file whenever it is absent, and it runs on every task,
        every inbound email and every scheduler pass, so a CRON.md lost to a
        mount fault comes back as this and the next tick deletes the
        schedule it was supposed to protect.

        So the question is lexical rather than semantic — both shapes parse
        to ``{}``:

        - no fence, or a fence holding **only comments and whitespace**:
          nothing has been stated, treat it as a template.
        - a fence holding **nothing at all**: the user's own empty list, and
          exactly what ``render_jobs_block([])`` writes when the last job is
          removed. Deleting the last job has to mean deleting it, which is
          the whole of ISSUE-369 defect 2.

        The residue is that emptying the fence by hand *while leaving a
        comment in it* still restores from the table. That is the pre-change
        behaviour for every empty-fence shape, it is the safe direction, and
        it is one blank line away from the answer the user wanted.
        """
        if self.block is None:
            return True
        stripped = self.block.strip()
        if not stripped:
            return False
        return all(
            line.lstrip().startswith("#") for line in stripped.splitlines()
        )

    @property
    def states_no_jobs(self) -> bool:
        """The file says, in as many words, that there are no jobs to run.

        False when every entry it *did* list was refused, which is a
        different fact and must not authorize the orphan sweep: an
        unreadable ``prompt_file`` (a mount fault, or a prompts directory the
        user moved) drops its job at parse time, so a one-job file would
        otherwise delete the row while the definition sits in the file — and
        nothing brings it back, because the next tick reads the same file the
        same way.
        """
        return not self.jobs and not self.skipped_entries


def _str_field(
    name: str, user_id: str, field: str, value, errors: list[str] | None = None,
) -> str:
    """A TOML string, stripped, or ``""`` with a warning. Never raises.

    Every field here used to be read as ``j.get(field, "").strip()``, which
    is an ``AttributeError`` for anything that is not a string — and the
    ``try/except`` around the parse closes before the loop, so ``name = 5``
    in a CRON.md raised out of the loader into the scheduler's per-user
    handler, taking every *other* job in that file with it. Warn-and-default,
    like ``_coerce_bool`` and the three validators beside it.
    """
    if isinstance(value, str):
        return value.strip()
    shown = repr(value)
    if len(shown) > 80:
        shown = shown[:77] + "..."
    logger.warning(
        "Job '%s' (user %s): %s must be a TOML string, got %s %s; ignoring it",
        name or "(unnamed)", user_id, field, type(value).__name__, shown,
    )
    if errors is not None:
        errors.append(
            f"Job '{name or '(unnamed)'}': {field} must be a TOML string, "
            f"got {type(value).__name__} {shown}"
        )
    return ""


def _validate_reach(
    name: str, user_id: str, value, errors: list[str] | None = None,
    unread: list[str] | None = None,
) -> str:
    """What a job's `reach` says, empty where it says nothing. `private` is the earlier
    spelling of `limited`. Anything else is limited with a warning: a typo must not
    read as a request for more. ``unread`` collects that sentence."""
    if errors is None:
        errors = []
    if unread is None:
        unread = []
    if value is None:
        return ""
    if not isinstance(value, str):
        _str_field(name, user_id, "reach", value, errors)
        unread.append(errors[-1])
        return "limited"
    if value in ("", "limited", "public", "full"):
        return value
    if value == "private":
        return "limited"
    shown = repr(value[:80])
    logger.warning("Job '%s' (user %s): reach %s is not limited, public or full; using limited",
                   name, user_id, shown)
    errors.append(f"Job '{name}': reach must be \"limited\", \"public\" or \"full\", got {shown}")
    unread.append(errors[-1])
    return "limited"


def _validate_send_mail(name: str, user_id: str, value, errors: list[str] | None = None) -> str:
    """What a job's `send_mail` says. Anything but the two values holds, with an
    error: a typo must not read as a request to send."""
    if value is None:
        return egress.SEND_MAIL_HELD
    if isinstance(value, str) and value in egress.SEND_MAIL_VALUES:
        return value
    shown = repr(value[:80]) if isinstance(value, str) else type(value).__name__
    logger.warning("Job '%s' (user %s): send_mail %s is not held or policy; holding its mail",
                   name, user_id, shown)
    if errors is not None:
        errors.append(f"Job '{name}': send_mail must be \"held\" or \"policy\", got {shown}")
    return egress.SEND_MAIL_HELD


def _validate_mail_posture(
    name: str, user_id: str, value, precheck: str, errors: list[str] | None = None,
) -> str:
    """What a job's `mail_posture` says. Anything else is unset, with an error,
    which derives the posture rather than turning it off. `correspondent` without a
    precheck has no trigger to bind to, so it is unset too."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or value not in MAIL_POSTURE_VALUES:
        shown = repr(value[:80]) if isinstance(value, str) else type(value).__name__
        logger.warning("Job '%s' (user %s): mail_posture %s is not correspondent or owner",
                       name, user_id, shown)
        if errors is not None:
            errors.append(
                f"Job '{name}': mail_posture must be \"correspondent\" or \"owner\", got {shown}"
            )
        return ""
    if value == CORRESPONDENT and not precheck:
        if errors is not None:
            errors.append(
                f"Job '{name}': mail_posture \"correspondent\" needs a precheck, "
                "which is what binds it to one message"
            )
        return ""
    return value


_ROOM_ASKS_NO_CREDENTIAL = (
    "a job with a room asks for no credential; it uses the credential's own room access"
)


def _validate_egress(
    name: str, config, user_id: str, value, errors: list[str] | None = None,
    unread: list[str] | None = None, *, room: object = "",
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The requests a job's `egress` may hold, normal form, duplicates gone, and the
    skills refused for now, which the file keeps.

    Names no entry in a log line: a hostname can carry data and this file is
    model-writable. `open:` and `public:` are refused because they name a job's
    text, which has its own request. A skill its owner could not approve, or an
    endpoint the deployment does not allow, is dropped, or a `once` job would wait
    on a button that refuses. So is a credential on a job with a ``room``, which has the
    credential's own access. One that names no credential the user has is kept as it is:
    saying so would tell a task what exists (#1391). ``unread`` collects a sentence for each entry that could
    not be read, which is no request and also not an entry the owner took out.
    """
    if errors is None:
        errors = []
    if unread is None:
        unread = []
    if not isinstance(value, list):
        logger.warning("Job '%s' (user %s): egress is not a list; ignoring it", name, user_id)
        errors.append(f"Job '{name}': egress must be a list of hosts, skill:<name> and credential:<name> entries")
        unread.append(errors[-1])
        return (), ()
    entries: dict[str, None] = {}
    kept: list[str] = []
    skills = None
    endpoints = None
    for position, raw in enumerate(value, start=1):
        try:
            parsed = egress.parse_entry(raw)
        except egress.EntryRefused as exc:
            logger.warning("Job '%s' (user %s): egress entry %d refused", name, user_id, position)
            errors.append(f"Job '{name}': egress entry {position}: {exc}")
            unread.append(errors[-1])
            continue
        if parsed.kind == egress.CREDENTIAL and egress.requested_credential(parsed.text):
            if room:
                errors.append(
                    f"Job '{name}': egress entry {position}: {_ROOM_ASKS_NO_CREDENTIAL}"
                )
                kept.append(parsed.text)
                continue
            entries[parsed.text] = None
            continue
        if parsed.kind not in (*egress.HOST_KINDS, "skill"):
            logger.warning("Job '%s' (user %s): egress entry %d refused", name, user_id, position)
            errors.append(
                f"Job '{name}': egress entry {position} must be a host, skill:<name> or credential:<name>; "
                'use reach = "public" to ask for public access'
            )
            unread.append(errors[-1])
            continue
        if parsed.kind == "skill":
            if skills is None:
                skills = _approvable_skills(config, user_id)
            if skills is not None and parsed.value not in skills:
                logger.warning(
                    "Job '%s' (user %s): egress entry %d refused", name, user_id, position,
                )
                errors.append(
                    f"Job '{name}': egress entry {position}: skill:{parsed.value} is not a "
                    "skill that needs approval and that you can use"
                )
                kept.append(parsed.text)
                continue
        if parsed.kind == "endpoint":
            if endpoints is None:
                endpoints = _allowed_endpoints(config, user_id)
            if endpoints is not None and not endpoints.allows(parsed.value):
                logger.warning(
                    "Job '%s' (user %s): egress entry %d refused", name, user_id, position,
                )
                errors.append(
                    f"Job '{name}': egress entry {position}: that address is not one this "
                    "deployment allows"
                )
                kept.append(parsed.text)
                continue
        entries[parsed.text] = None
    if len(entries) > egress.MAX_DECLARED:
        errors.append(
            f"Job '{name}': egress lists more than {egress.MAX_DECLARED} entries; "
            "the rest are ignored"
        )
        unread.append(errors[-1])
    return tuple(entries)[:egress.MAX_DECLARED], tuple(kept)


def _approvable_skills(config, user_id: str):
    """The skills this owner could approve, or None when that cannot be read now. A
    passing fault must not cost a job its request, so None keeps the entry."""
    from .skills import _loader

    try:
        return _loader.usable_external_skills(config, user_id)
    except Exception as exc:  # noqa: BLE001 - one job's field must not stop the file
        logger.warning("cron_egress_skills_unavailable: %s", type(exc).__name__)
        return None


def _allowed_endpoints(config, user_id: str):
    """What this owner's deployment allows, or None when that cannot be read now, which
    keeps the entry as `_approvable_skills` does. The task's own check still decides."""
    from . import db

    try:
        with db.get_db(config.db_path) as conn:
            return egress.operator_endpoints(conn, config, user_id)
    except Exception as exc:  # noqa: BLE001 - one job's field must not stop the file
        logger.warning("cron_egress_endpoints_unavailable: %s", type(exc).__name__)
        return None


def load_cron_document(config, user_id: str) -> "CronDocument | None":
    """Load a user's CRON.md as a document: the bytes, the fence, the jobs.

    ``None`` for every case the file cannot be read as one — no mount, no
    file, an unreadable or non-UTF-8 one, or a fence whose TOML does not
    parse. A caller that gets ``None`` knows nothing about what the user
    wants and must not write anything back on the strength of it; the
    previous definitions stay in force.
    """
    if not config.has_workspace:
        return None

    # Hardened like every other host-side read of `{bot_dir}/config/`
    # (ISSUE-339). This one runs on the scheduler's own cron-sync tick, so a
    # FIFO planted at CRON.md blocked that loop rather than one task, and a
    # symlink fed an arbitrary daemon-readable file to the TOML parser.
    from .storage import read_user_config_file  # noqa: PLC0415 - import cycle

    content = read_user_config_file(config, user_id, "CRON.md")
    if content is None or not content:
        return None

    return parse_cron_document(content, config, user_id)


def content_digest(text: str) -> str:
    """The digest that ties a declared request to the task whose CRON.md text the sync
    read: the sync's `egress_refused.file_digest` and a task's `tasks.cron_md_digest`
    both come from here, over the text `read_user_config_file` returned (#1336)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_cron_document(content: str, config, user_id: str) -> "CronDocument | None":
    """Parse already-read bytes with the same hold guard as the scheduler."""
    return _parse_cron_document(content, config, user_id)[0]


def cron_document_errors(content: str, config, user_id: str) -> list[str]:
    """Why the scheduler would hold this CRON.md or drop part of it.

    The web editor's validator. The same parse the sync runs, so it accepts
    exactly the language the daemon loads: an empty list means every job the
    file states will be scheduled as written.
    """
    doc, errors = _parse_cron_document(content, config, user_id)
    if doc is not None:
        return list(doc.errors) + job_room_problems(config, user_id, doc.jobs)
    return errors


def unloaded_file_problems(config, user_id: str) -> list[str] | None:
    """What the owner is told where `load_cron_document` has no document: why the whole
    file does not load, nothing where there is none, and None where it cannot be read."""
    from .storage import read_user_config_file, user_config_file_lexists  # noqa: PLC0415

    content = read_user_config_file(config, user_id, "CRON.md") if config.has_workspace else None
    if content:
        doc, errors = _parse_cron_document(content, config, user_id)
        return errors if doc is None else None
    if content == "" or user_config_file_lexists(config, user_id, "CRON.md") is False:
        return []
    return None


def owner_problems(conn, config, user_id: str, doc: "CronDocument") -> list[str]:
    """What the owner is told about their CRON.md, a sentence each, held entries first."""
    held = [
        f"{why}. The job does not run until this is corrected, and keeps its approvals"
        for why in doc.held.values()
    ]
    refused = _room_refusals(conn, config, user_id, doc.jobs)
    far = once_jobs_a_year_away(
        conn, config, user_id, [job for job in doc.jobs if job.name not in refused],
    )
    return list(dict.fromkeys(
        [*held, *doc.owner_errors, *_room_problem_sentences(refused), *far],
    ))


def _room_problem_sentences(refused: dict[str, str]) -> list[str]:
    return [
        f"Job '{name}': {reason}, so it is not scheduled"
        for name, reason in refused.items()
    ]


def job_room_problems(config, user_id: str, jobs: list["CronJob"]) -> list[str]:
    """A sentence per job the sync drops for naming a room ``user_id`` is not
    in (#979), for the validators that show the file's problems. Asked of the
    database now, so a room left since the last sync shows here too."""
    if config is None or not getattr(config, "db_path", None) or not jobs:
        return []
    try:
        with db.get_db(config.db_path) as conn:
            refused = _room_refusals(conn, config, user_id, jobs)
    except Exception as exc:  # noqa: BLE001 — a validator reports, it does not fail
        logger.warning("could not check CRON.md rooms for %s: %s", user_id, type(exc).__name__)
        return []
    return _room_problem_sentences(refused)


def _parse_cron_document(
    content: str, config, user_id: str,
) -> "tuple[CronDocument | None, list[str]]":
    """The document, or None with the reason the whole file is held."""
    opener = _TOML_FENCE_OPEN_RE.search(content)
    if opener is None:
        if _BACKTICK_RUN_RE.search(content):
            # Backticks, but not a marker this module recognises: a fence
            # indented under a list item, one wrapped in four backticks
            # because the jobs themselves contain three, one inside a
            # blockquote, a `see ```toml` in a sentence. Reading any of those
            # as "the user has authored no jobs" hands the file to the
            # restore branch, which rewrites the whole document from the
            # table and takes the user's prose with it. Hold instead. The
            # cost is a schedule that stops tracking the file until it is
            # fixed; the alternative is losing the file.
            logger.warning(
                "CRON.md for %s has backtick fences but no toml block this "
                "reader can resolve; the previous job definitions stay in "
                "force and the file is left alone", user_id,
            )
            return None, [
                "The file has backtick fences but no ```toml block on a line "
                "of its own, so no jobs can be read from it"
            ]
        # A document with no toml fence. Distinct from a fence holding no
        # jobs, and the whole reason this function exists.
        return CronDocument(content=content, block=None, block_span=None, jobs=[]), []

    closer = _TOML_FENCE_CLOSE_RE.search(content, opener.end())
    if closer is None:
        # An opener with no closer. Not "no fence": the user is halfway
        # through an edit, or the file was written short, and the jobs
        # they are typing are in there. Reading it as a template hands it
        # to the restore branch, which writes a whole fresh document over
        # the top — so refuse it the way an unparseable fence is refused
        # and let the next tick find a finished file.
        logger.warning(
            "CRON.md for %s opens a toml fence and never closes it; the "
            "previous job definitions stay in force", user_id,
        )
        return None, ["The ```toml fence is opened and never closed"]

    # The block is everything between the two marker lines. Neither marker's
    # own indent is inside it, so a splice through `block_span` writes both
    # back exactly as the user indented them.
    block_span = (opener.end(), closer.start())
    toml_str = content[block_span[0]:block_span[1]]
    try:
        data = tomli.loads(toml_str)
    except Exception as e:
        logger.warning(
            "Failed to parse CRON.md for %s: %s; the previous job definitions "
            "stay in force", user_id, e,
        )
        return None, [f"TOML error: {e}"]

    errors: list[str] = []
    unread: dict[str, CronJob] = {}
    spans: list[tuple[str, int, int]] = []
    jobs, skipped, refused_names = _parse_jobs(data, config, user_id, errors, unread, spans)
    held, owner_errors = _sort_entry_errors(errors, spans, {j.name for j in jobs}, refused_names, unread)
    return CronDocument(
        content=content,
        block=toml_str,
        block_span=block_span,
        jobs=jobs,
        skipped_entries=skipped,
        refused_names=refused_names,
        unread_names=frozenset(unread),
        held=held,
        unnamed=any(not name for name, _start, _end in spans),
        unread_jobs=tuple(unread.values()),
        owner_errors=tuple(owner_errors),
        errors=tuple(errors),
    ), errors


def _sort_entry_errors(
    errors: list[str], spans: list[tuple[str, int, int]], accepted: set[str],
    refused: frozenset[str], unread: "dict[str, CronJob]",
) -> tuple[dict[str, str], list[str]]:
    """The held entries with their reasons, and what the owner is told of: one sentence
    for an entry that does not load, and each one of an entry that does."""
    held: dict[str, str] = {}
    told = [] if spans else list(errors)
    for name, start, end in spans:
        said = errors[start:end]
        if not said or (name in unread and name not in accepted):
            continue
        if name in accepted:
            told.extend(said)
        elif name and name not in refused:
            held[name] = ". ".join(said)
        else:
            told.append(". ".join(said))
    return held, told


def load_cron_jobs(config, user_id: str) -> list[CronJob] | None:
    """
    Load scheduled job definitions from a user's CRON.md file.

    Returns list of CronJob, or None if file doesn't exist or mount not
    configured. A thin wrapper over :func:`load_cron_document`, for the
    callers that want the jobs and nothing else.
    """
    doc = load_cron_document(config, user_id)
    return None if doc is None else doc.jobs


def _parse_jobs(
    data: dict, config, user_id: str, errors: list[str] | None = None,
    unread: "dict[str, CronJob] | None" = None, spans: list[tuple[str, int, int]] | None = None,
) -> tuple[list[CronJob], int, frozenset[str]]:
    """Build the ``CronJob`` list from a parsed toml block. Never raises.

    Everything reachable from here is user-authored TOML, so nothing may
    assume a type: ``jobs`` is whatever the file says it is, an entry in it
    likewise, and every scalar goes through ``_str_field`` or
    ``_coerce_bool``. A malformed entry costs itself and no other.

    Returns the jobs **and how many entries were refused**, which is what
    lets ``CronDocument.states_no_jobs`` tell an empty job list from a job
    list nothing survived. The count is derived at the end rather than
    incremented at each of the six ``continue``s below, so a seventh cannot
    forget to keep it.

    The one exception is a ``prompt_file`` the path rule refuses
    (``refused``): that is the file stating a job that can never run, not a
    fault that may clear, so it must not hold the sync. Holding it kept the
    row a pre-ISSUE-596 read wrote, with another user's text as its prompt,
    running for as long as the file said what it says.

    ``errors``, when given, collects each drop and each ignored field as a
    sentence for the user, plus a non-admin ``command`` job: that one parses
    and is dropped at sync, so without saying so here the author never
    learns why it does not run.

    ``spans``, when given, collects each entry's name with where its own sentences are
    in ``errors``, so a new ``continue`` below needs no bookkeeping of its own.
    """
    if errors is None:
        errors = []
    if spans is None:
        spans = []
    jobs = []
    refused: set[str] = set()
    seen_names: set[str] = set()
    raw_jobs = data.get("jobs", [])
    if not isinstance(raw_jobs, list):
        logger.warning(
            "Ignoring 'jobs' in CRON.md for %s: expected an array of tables, "
            "got %s", user_id, type(raw_jobs).__name__,
        )
        errors.append("'jobs' must be an array of [[jobs]] tables")
        # One refused entry rather than none: the file did state something
        # under `jobs`, so this must not read as "the user has no jobs" and
        # authorize the orphan sweep.
        return jobs, 1, frozenset()
    for entry in raw_jobs:
        start = len(errors)
        _parse_job(entry, config, user_id, jobs, errors, refused, unread, seen_names)
        name = entry.get("name") if isinstance(entry, dict) else None
        spans.append((name.strip() if isinstance(name, str) else "", start, len(errors)))

    return jobs, len(raw_jobs) - len(jobs) - len(refused), frozenset(refused)


def _parse_job(
    j, config, user_id: str, jobs: list[CronJob], errors: list[str],
    refused: set[str], unread: "dict[str, CronJob] | None", seen_names: set[str],
) -> None:
    """One entry: appended to ``jobs``, or left out with its reason in ``errors``."""
    if not isinstance(j, dict):
        logger.warning(
            "Skipping entry in CRON.md for %s: expected a [[jobs]] table, "
            "got %s", user_id, type(j).__name__,
        )
        errors.append("An entry under 'jobs' is not a [[jobs]] table")
        return
    name = _str_field("", user_id, "name", j.get("name", ""), errors)
    cron = _str_field(name, user_id, "cron", j.get("cron", ""), errors)
    prompt = _str_field(name, user_id, "prompt", j.get("prompt", ""), errors)
    command = _str_field(name, user_id, "command", j.get("command", ""), errors)
    prompt_file = _str_field(
        name, user_id, "prompt_file", j.get("prompt_file", ""), errors)
    precheck = _str_field(name, user_id, "precheck", j.get("precheck", ""), errors)
    if not name or not cron:
        logger.warning(
            "Skipping incomplete job in CRON.md for %s: name=%r cron=%r",
            user_id, name, cron,
        )
        errors.append(
            f"Job '{name or '(unnamed)'}': needs both a name and a cron schedule"
        )
        return
    if name.startswith(_MODULE_JOB_PREFIX):
        errors.append(
            f"Job '{name}': names starting with '{_MODULE_JOB_PREFIX}' are reserved for "
            "Istota's own jobs, so it is not scheduled. Give it another name"
        )
    # A row with a schedule croniter refuses raised out of `check_scheduled_jobs`
    # and stopped every user's jobs behind it, every tick (#959).
    if not croniter.is_valid(cron):
        logger.warning(
            "Skipping job '%s' in CRON.md for %s: cron is not a valid expression",
            name, user_id,
        )
        errors.append(f"Job '{name}': cron {cron[:80]!r} is not a cron schedule")
        return
    # Dropped like a bad cron, never read as UTC or as the user's zone: a typo
    # would move the job by hours with nothing said (#976).
    raw_timezone = j.get("timezone", "")
    timezone = _str_field(name, user_id, "timezone", raw_timezone, errors)
    if not isinstance(raw_timezone, str):
        return
    if timezone not in ("", USER_CLOCK) and not is_valid_timezone(timezone):
        logger.warning(
            "Skipping job '%s' in CRON.md for %s: timezone %r does not load",
            name, user_id, timezone[:80],
        )
        errors.append(
            f"Job '{name}': timezone {timezone[:80]!r} is not a timezone Istota knows"
        )
        return
    # Resolve prompt_file to prompt contents
    if prompt_file:
        if prompt or command:
            logger.warning(
                "Skipping job '%s' in CRON.md for %s: prompt_file cannot be combined with prompt or command",
                name, user_id,
            )
            errors.append(
                f"Job '{name}': prompt_file cannot be combined with "
                "prompt or command"
            )
            return
        text, reason, definitive = read_owner_text(config, user_id, prompt_file)
        if text is None:
            logger.warning(
                "Skipping job '%s' in CRON.md for %s: cannot read prompt_file %s: %s",
                name, user_id, prompt_file, reason,
            )
            errors.append(
                f"Job '{name}': cannot read prompt_file {prompt_file}: {reason}"
            )
            if definitive:
                refused.add(name)
            elif unread is not None:
                problems: tuple[list[str], list[str]] = ([], [])
                reach = _validate_reach(name, user_id, j.get("reach"), None, problems[0])
                declared, kept = _validate_egress(
                    name, config, user_id, j.get("egress", []), None, problems[1],
                    room=j.get("room"),
                )
                unread[name] = CronJob(
                    name=name, cron=cron, reach=reach, egress=declared, egress_kept=kept,
                    reach_problem=" ".join(problems[0]), egress_problem=" ".join(problems[1]),
                )
            return
        prompt = text.strip()
    if prompt and command:
        logger.warning(
            "Skipping job '%s' in CRON.md for %s: cannot have both prompt and command",
            name, user_id,
        )
        errors.append(f"Job '{name}': cannot have both prompt and command")
        return
    if not prompt and not command:
        logger.warning(
            "Skipping job '%s' in CRON.md for %s: must have either prompt or command",
            name, user_id,
        )
        errors.append(f"Job '{name}': needs a prompt, a prompt_file or a command")
        return
    if precheck and command:
        logger.warning(
            "Skipping job '%s' in CRON.md for %s: a precheck goes with a prompt, not a command",
            name, user_id,
        )
        errors.append(f"Job '{name}': precheck goes with a prompt or prompt_file, not a command")
        return
    model = _str_field(name, user_id, "model", j.get("model", ""), errors)
    effort = _str_field(name, user_id, "effort", j.get("effort", ""), errors)
    if effort:
        _validate_effort(name, user_id, effort)
    # Through `_str_field` like `model` and `effort` beside it. Read as
    # written, `brain = ["a"]` is a `TypeError` out of `_validate_brain`'s
    # frozenset membership, and the `try/except` around the parse closes
    # before this loop — so one job's typo costs every *other* job in the
    # file, which is the failure `_str_field` exists for. A scalar is
    # quieter and no better: it reaches a sqlite bind through
    # `_file_owned_values` and `brain = 5` is stored as the string "5".
    brain = _str_field(name, user_id, "brain", j.get("brain", ""), errors)
    if brain:
        _validate_brain(name, user_id, brain)
    # Admin-only like `brain` (`fj_provider_or_none`); read here so the
    # model is resolved within the provider the job will run on.
    provider = _str_field(name, user_id, "provider", j.get("provider", ""), errors)
    owner_is_admin = config.is_admin(user_id)
    model_refused = bool(model) and not _validate_model(
        name, user_id, model, config,
        brain if owner_is_admin else "",
        errors,
        provider=provider if owner_is_admin else "",
    )
    model_split = None
    if model and not model_refused:
        model_split = _split_model(
            model, config, brain if owner_is_admin else "",
            provider if owner_is_admin else "", owner_is_admin,
        )
    room = _str_field(name, user_id, "room", j.get("room", ""), errors)
    # `room` is the task's conversation token, joined under `Channels/` and
    # bound read-write, so a name that is not a token can never run (#979).
    # Refused rather than skipped, so a held sync still removes its row.
    if room:
        try:
            validate_conversation_token(room)
        except ValueError:
            logger.warning(
                "Skipping job '%s' in CRON.md for %s: room is not a "
                "conversation token", name, user_id,
            )
            errors.append(f"Job '{name}': room {room[:80]!r} is not a room token")
            refused.add(name)
            return
    target = _str_field(name, user_id, "target", j.get("target", ""), errors)
    if target:
        _validate_target(name, user_id, target, config)
        _validate_room_pairing(name, user_id, target, room)
    reach_unread: list[str] = []
    reach = _validate_reach(name, user_id, j.get("reach"), errors, reach_unread)
    egress_unread: list[str] = []
    declared, egress_kept = _validate_egress(
        name, config, user_id, j.get("egress", []), errors, egress_unread, room=room,
    )
    job = CronJob(
        name=name,
        cron=cron,
        timezone=timezone,
        prompt=prompt,
        command=command,
        prompt_file=prompt_file,
        target=target,
        room=room,
        enabled=_coerce_bool(
            name, user_id, "enabled", j.get("enabled", True), True, errors),
        silent_unless_action=_coerce_bool(
            name, user_id, "silent_unless_action",
            j.get("silent_unless_action", False), False, errors),
        skip_log_channel=_coerce_bool(
            name, user_id, "skip_log_channel",
            j.get("skip_log_channel", False), False, errors),
        once=_coerce_bool(
            name, user_id, "once", j.get("once", False), False, errors),
        model=model,
        effort=effort,
        brain=brain,
        provider=provider,
        # Through `_str_field` like its neighbours rather than `str()`:
        # this one names a shared_kv namespace, so `publish_shared_kv = 5`
        # coerced to the namespace "5" is the one string field where a
        # silent coercion has a consequence outside the job.
        publish_shared_kv=_str_field(
            name, user_id, "publish_shared_kv",
            j.get("publish_shared_kv", ""), errors),
        publish_shared_kv_trusted=_coerce_bool(
            name, user_id, "publish_shared_kv_trusted",
            j.get("publish_shared_kv_trusted", False), False, errors),
        reach=reach,
        egress=declared,
        send_mail=_validate_send_mail(name, user_id, j.get("send_mail"), errors),
        precheck=precheck,
        mail_posture=_validate_mail_posture(
            name, user_id, j.get("mail_posture"), precheck, errors),
        egress_kept=egress_kept,
        reach_problem=" ".join(reach_unread),
        egress_problem=" ".join(egress_unread),
        reach_written=j["reach"] if reach_unread else "",
        egress_written=j["egress"] if egress_unread else None,
        model_refused=model_refused,
        model_split=model_split,
    )
    if config is not None and fj_is_disallowed_command(job, config.is_admin(user_id)):
        if _needs_admin(command):
            errors.append(
                f"Job '{name}': command jobs are admin-only; use a prompt, or "
                "a plain `istota-skill <skill> ...` command"
            )
        else:
            errors.append(
                f"Job '{name}': a shell precheck is admin-only; use a plain "
                "`istota-skill <skill> ...` precheck"
            )
    # A row is keyed on its name, so a second accepted entry would fail
    # the sync or overwrite the first (#1019). Checked here, at acceptance,
    # so a broken first copy does not take a fixed second copy with it.
    if name in seen_names:
        logger.warning(
            "Skipping job '%s' in CRON.md for %s: an earlier job has that name",
            name, user_id,
        )
        errors.append(
            f"Job '{name}': another job above already has this name; "
            "only the first one runs"
        )
        return
    seen_names.add(name)
    jobs.append(job)


# Every character TOML requires an escape for inside a basic string, plus the
# tab — legal raw, but invisible to whoever opens CRON.md next.
_TOML_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
    # Not a TOML rule, and no longer the load-bearing guard it was written
    # as. When ISSUE-385 added this, the fence was closed by the first ```
    # the reader saw anywhere, so a value holding three backticks truncated
    # the block mid-string and froze the whole schedule — that failure
    # arriving through the container rather than the grammar. ISSUE-386 then
    # anchored both markers to a line of their own, and every value here
    # renders on one line, so a rendered ``` can no longer begin one.
    # Kept as defence in depth, since it is one line and it stops either
    # half's assumption from silently becoming the other's problem. Escaped
    # as a code point, which ``tomli`` decodes straight back, so the value
    # round-trips and only the rendered spelling changes.
    "`": "\\u0060",
}


def _toml_as_written(key: str, value: object) -> str:
    """A field whose value did not read, back as its author wrote it, on one line."""
    return f"{key} = {toml_value(value)}".replace("`", _TOML_ESCAPES["`"])


def _toml_string(key: str, value: str) -> str:
    """Format a TOML key-value pair as an escaped single-line basic string.

    **Every string field goes through here**, including the ones that used to
    be interpolated raw (``name``, ``cron``, ``target``, ``room``, ``model``,
    ``effort``). A basic string interprets backslash escapes, so a value
    passed through untouched breaks the document three different ways, and
    only the first is loud (ISSUE-385):

    - an unescaped ``\\`` that is not a valid escape, a raw ``"``, or a raw
      control character make the line invalid, so ``tomli`` refuses the
      whole fence and the user's entire schedule freezes until they repair
      the file by hand;
    - a backslash that *is* a valid escape (``\\b``, ``\\t``) parses cleanly and
      comes back as a different character, so the job silently becomes a
      different job;
    - the old triple-quoted branch ate a leading newline, because TOML trims
      one directly after the opening delimiter.

    That the list is round-tripped rather than merely written is what makes
    all three destructive: the daemon re-renders every job from the parsed
    list on any rewrite, so a value typed correctly by hand is destroyed the
    first time ``!cron disable`` touches the file.

    **One form, not two.** The triple-quoted branch this replaces was not a
    way out — it has the same escaping rule and failed the same way, and it
    carried two sub-rules of its own (a run of three quotes, a trailing
    quote) that are places for a bug to hide. A multiline value now renders
    on one line with ``\\n`` escapes, which is the whole cost, and it lands
    almost nowhere: ``_externalize_multiline_prompts`` moves a multiline
    ``prompt`` into ``scripts/prompts/*.txt`` before any write, so what
    reaches this with a newline in it is a multiline ``command`` — or, rarely,
    another field that a hand-written triple-quoted value put an interior
    newline into, since ``_str_field`` strips the ends and nothing else.
    """
    out = []
    for ch in value:
        escape = _TOML_ESCAPES.get(ch)
        if escape is not None:
            out.append(escape)
        elif ord(ch) < 0x20 or ch == "\x7f":
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return f'{key} = "{"".join(out)}"'


def render_jobs_block(jobs: list[CronJob]) -> str:
    """The toml source for a job list: no fence, no header, no document.

    This is the part of CRON.md that is *regenerated*. Everything else in the
    file — the header, prose above or below the fence, a second fence — is
    the user's and is spliced around this by ``_write_cron_md`` rather than
    rebuilt. Ends with a newline when there is anything to render and is
    empty otherwise, so that the closing fence lands on its own line either
    way.

    What it cannot preserve is anything inside the fence the parsed ``CronJob``
    list never held: a comment, a key the parser does not read, and a
    ``[[jobs]]`` table that was skipped (a typo in a key, an unreadable
    ``prompt_file``). The writers therefore do not render a document holding a
    skipped table (``document_hides_jobs``). Outside the fence is kept byte for
    byte, and inside it is regenerated.

    Two cosmetic limits of the splice, for the same reason: the rendered
    lines end in ``\\n``, so a CRLF document comes back with LF inside the
    fence and CRLF around it, and a fence indented inside a list item is
    re-emitted at column 0. Both still parse and both round-trip, so they are
    stated rather than handled.
    """
    lines = []

    for i, job in enumerate(jobs):
        if i > 0:
            lines.append("")
        lines.append("[[jobs]]")
        lines.append(_toml_string("name", job.name))
        lines.append(_toml_string("cron", job.cron))
        if job.timezone:
            lines.append(_toml_string("timezone", job.timezone))
        if job.command:
            lines.append(_toml_string("command", job.command))
        elif job.prompt_file:
            lines.append(_toml_string("prompt_file", job.prompt_file))
        else:
            lines.append(_toml_string("prompt", job.prompt))
        if job.target:
            lines.append(_toml_string("target", job.target))
        if job.room:
            lines.append(_toml_string("room", job.room))
        if not job.enabled:
            lines.append("enabled = false")
        if job.silent_unless_action:
            lines.append("silent_unless_action = true")
        if job.skip_log_channel:
            lines.append("skip_log_channel = true")
        if job.once:
            lines.append("once = true")
        if job.model:
            lines.append(_toml_string("model", job.model))
        if job.effort:
            lines.append(_toml_string("effort", job.effort))
        if job.brain:
            lines.append(_toml_string("brain", job.brain))
        if job.provider:
            lines.append(_toml_string("provider", job.provider))
        if job.publish_shared_kv:
            lines.append(_toml_string("publish_shared_kv", job.publish_shared_kv))
        if job.publish_shared_kv_trusted:
            lines.append("publish_shared_kv_trusted = true")
        if job.reach:
            lines.append(
                _toml_string("reach", job.reach)
                if job.reach_written == "" else _toml_as_written("reach", job.reach_written)
            )
        if job.egress_written is not None:
            lines.append(_toml_as_written("egress", job.egress_written))
        elif job.egress or job.egress_kept:
            # `parse_entry`'s normal form holds nothing a basic string has to escape.
            quoted = ", ".join(f'"{entry}"' for entry in (*job.egress, *job.egress_kept))
            lines.append(f"egress = [{quoted}]")
        if job.send_mail != egress.SEND_MAIL_HELD:
            lines.append(_toml_string("send_mail", job.send_mail))
        if job.precheck:
            lines.append(_toml_string("precheck", job.precheck))
        if job.mail_posture:
            lines.append(_toml_string("mail_posture", job.mail_posture))

    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def generate_cron_md(jobs: list[CronJob]) -> str:
    """Generate a whole CRON.md document from a list of CronJob definitions.

    Byte for byte what it always emitted. Used only where there is no
    existing document to splice into: the one-time migration from the table,
    and the seeded-template restore. Anywhere a file already exists, the
    splice in ``_write_cron_md`` is what runs.
    """
    return "# Scheduled Jobs\n\n```toml\n" + render_jobs_block(jobs) + "```\n"


def _prompt_file_name(name: str) -> str:
    """Return a readable filename for a generated cron prompt."""
    filename = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-")
    filename = filename or "job"
    if len(filename.encode()) <= 200:
        return filename
    digest = hashlib.sha256(name.encode()).hexdigest()[:8]
    return f"{filename[:191]}-{digest}"


def _disambiguate_prompt_file_name(filename: str, name: str) -> str:
    """Add a stable job-name digest while keeping the filename bounded."""
    digest = hashlib.sha256(name.encode()).hexdigest()[:8]
    return f"{filename[:191]}-{digest}"


def _write_generated_prompt(dir_fd: int, filename: str, prompt: str) -> None:
    """Create a generated prompt file without replacing unrelated content.

    Opened relative to ``dir_fd`` with ``O_EXCL | O_NOFOLLOW``, so a link
    planted at the name is ``FileExistsError`` rather than followed. An
    existing file is compared through the same hardened reader the load path
    uses, and anything that is not this exact prompt raises.
    """
    from .skills._loader import read_overlay_bytes  # noqa: PLC0415 - import cycle

    data = prompt.encode("utf-8")
    try:
        fd = os.open(
            filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
            dir_fd=dir_fd,
        )
    except FileExistsError:
        existing, reason, _size = read_overlay_bytes(
            Path(filename), max_bytes=OWNER_FILE_MAX_BYTES, dir_fd=dir_fd,
        )
        if reason is not None or existing != data:
            raise
        return
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _externalize_multiline_prompts(config, user_id: str, jobs: list[CronJob]) -> None:
    """Move inline multiline prompts into files before CRON.md is rewritten.

    Raises ``OSError`` on a refusal, which ``_write_cron_md`` turns into a
    refused write. The reference written into CRON.md is checked against
    ``skill_host_paths.owner_path_parts`` before anything is created, so a file this
    writes is one ``storage.read_owner_text`` will read back.
    """
    prompts_dir_ref = f"{get_user_scripts_path(user_id, config.bot_dir_name)}/prompts"
    pending = [
        job for job in jobs
        if not (
            job.command
            or job.prompt_file
            or ("\r" not in job.prompt and "\n" not in job.prompt)
        )
    ]
    if not pending:
        return

    parts = owner_path_parts(f"{prompts_dir_ref}/x", user_id)
    root = config.workspace_root(user_id)
    if parts is None or root is None:
        raise PermissionError(f"prompts directory outside the owner's tree for {user_id}")
    dir_fd = _open_or_create_dirs(root, parts[:-1])
    try:
        assigned_names: dict[str, str] = {}
        for job in pending:
            stem = _prompt_file_name(job.name)
            if stem in assigned_names and assigned_names[stem] != job.name:
                stem = _disambiguate_prompt_file_name(stem, job.name)
            assigned_names[stem] = job.name
            filename = f"{stem}.txt"
            try:
                _write_generated_prompt(dir_fd, filename, job.prompt)
            except FileExistsError:
                digest = hashlib.sha256(job.prompt.encode()).hexdigest()[:8]
                filename = f"{stem}-{digest}.txt"
                _write_generated_prompt(dir_fd, filename, job.prompt)
            job.prompt_file = f"{prompts_dir_ref}/{filename}"
    finally:
        os.close(dir_fd)


def _write_cron_md(
    config,
    user_id: str,
    jobs: list[CronJob],
    doc: "CronDocument | None" = None,
    *,
    externalize_prompts: bool = True,
    block: str | None = None,
    conn=None,
) -> bool:
    """Write CRON.md, externalizing inline multiline prompts first.

    ``block``, with a ``doc``, is spliced in as it stands instead of a rendering
    of ``jobs``. A caller that may be inside a write transaction passes its ``conn``
    (`storage.note_cron_md_write`).

    **With a ``doc``, only the toml block is replaced.** Every other byte of
    the file the caller read is written back unchanged: the header, a
    paragraph of the user's own notes above or below the fence, a second
    toml fence further down. Without one — the migration paths, where there
    is no document to preserve — it writes ``generate_cron_md`` as before.

    A ``doc`` whose ``block_span`` is ``None`` (a file with no fence at all)
    also takes the whole-document path, since there is nothing to splice
    into. Defensive rather than reached: the document-passing callers return
    False before the write when the file has no fence, because a document
    with no fence parses to no jobs and none of them finds the job it was
    asked to change.

    Through the contained directory and the hardened writer, like every other
    host-side write into `{bot_dir}/config/` (ISSUE-339): `mkdir(parents=True)`
    on an unresolved path follows a link at `config/`, and a plain `write_text`
    follows one at `CRON.md`.

    **Returns whether the file now says what the caller asked for**, which is
    what every caller was already claiming and none of them knew. This runs on
    an rclone FUSE mount, so a write is a thing that fails — and
    ``migrate_db_jobs_to_file``, ``update_job_enabled_in_cron_md`` and
    ``remove_job_from_cron_md`` below all returned an unconditional ``True``,
    so ``!cron disable`` reported success, disabled the table row alone, and
    the next sync tick read the unchanged file and switched the job back on
    (ISSUE-369).

    **False, never an exception**, which is the contract ``write_regular_file``
    already states and the reason the two steps in front of it are guarded
    here. ``write_regular_file`` is safe on its own; the two ``mkdir`` calls
    that precede it are not, and ``exist_ok`` covers only ``FileExistsError``
    — a directory that cannot be *created* (an unwritable parent, or the
    ``ENOTCONN``/``EIO`` a dropped FUSE mount answers with, which is exactly
    the failure this whole change is about) raised straight through. The
    scheduler's once-job caller is why that matters, and ISSUE-387 changed
    which failure it would cause. It used to run inside the still-open write
    transaction that had just deleted the job row, so an exception rolled the
    task's own completion back with it and the one-shot ran a second time. It
    now runs *after* that transaction has committed, so an exception instead
    escapes ``process_one_task`` with the task already recorded complete: the
    result is never delivered to Talk or email, no terminal task event is
    emitted, and nothing retries. Either way it is strictly worse than the
    file being stale, which is what the contract exists to guarantee — and the
    contract is restated on ``remove_job_from_cron_md``, since that is the
    name the scheduler actually depends on.

    One thing survives a ``False``: ``_externalize_multiline_prompts`` writes
    ``scripts/prompts/*.txt`` and stamps ``job.prompt_file`` before anything is
    written here, so a refused write leaves a prompt file no CRON.md refers
    to. Harmless and idempotent (``_write_generated_prompt`` compares content
    on a collision), but it is not evidence the write landed.
    """
    from .storage import write_user_config_file  # noqa: PLC0415

    try:
        if externalize_prompts:
            _externalize_multiline_prompts(config, user_id, jobs)
    except OSError as e:
        logger.warning(
            "cron_md_write_refused user=%s reason=prompt_externalize errno=%s",
            user_id, e.errno,
        )
        return False
    # Made and written through one descriptor walked from the user's root, so
    # a `config` swapped for a link to another user's is refused (ISSUE-981).
    return write_user_config_file(
        config, user_id, "CRON.md", _cron_md_content(jobs, doc, block), conn=conn,
    )


def _cron_md_content(
    jobs: list[CronJob], doc: "CronDocument | None", block: str | None = None,
) -> str:
    """The whole file for this job list: spliced into ``doc``, or generated."""
    if doc is not None and doc.block_span is not None:
        start, end = doc.block_span
        new_block = render_jobs_block(jobs) if block is None else block
        return doc.content[:start] + new_block + doc.content[end:]
    return generate_cron_md(jobs)


# ---------------------------------------------------------------------------
# Column ownership
#
# Two authors write a ``scheduled_jobs`` row. The user authors the definition
# in CRON.md — name, schedule, what to run, where to send it, the flags — and
# the file is authoritative for all of it. The daemon authors the runtime
# state, and the table is authoritative for that.
#
# The split used to hold by omission: the state columns survived a sync
# because nobody had put them in the ``updates`` dict. Nothing said so and
# nothing checked, so the next column added to the table inherited whichever
# behaviour its author happened to give it. These three sets state the split,
# the sync writes exactly ``FILE_OWNED_COLUMNS`` on both paths rather than
# restating the list, and ``TestColumnOwnership`` requires the three to
# partition ``PRAGMA table_info(scheduled_jobs)`` exactly — so a column added
# to the table without an owner fails the suite.
#
# Two things the sets do not say, and a reader filing a new column needs
# both. They are about **who wins on a sync tick**, not about who may ever
# write a column: ``db.disable_scheduled_job`` writes ``enabled`` from the
# ``!cron disable`` verb, which writes the file in the same breath, so the
# sync reading it back is the mechanism working rather than an arbitration.
# The daemon's failure path writes ``auto_disabled_at`` instead and this sync
# never overwrites it. And they describe this sync alone —
# ``scheduler._sync_module_jobs`` is a third writer with its own rules for
# ``_module.*`` rows, which the sync filters out of both the file loop and the
# orphan sweep.
# ---------------------------------------------------------------------------

#: Columns CRON.md authors. The sync writes exactly these on every tick.
FILE_OWNED_COLUMNS = frozenset({
    "cron_expression",
    "timezone",
    "prompt",
    "command",
    "skill",
    "skill_args",
    "conversation_token",
    "output_target",
    "enabled",
    "silent_unless_action",
    "skip_log_channel",
    "once",
    "model",
    "effort",
    "brain",
    "provider",
    "publish_shared_kv",
    "publish_shared_kv_trusted",
    "reach",
    "egress_request",
    "send_mail",
    "precheck",
    "mail_posture",
})

#: Columns the daemon authors. The sync never writes one *from the file*, and
#: the three exceptions are resets rather than values out of CRON.md: the
#: ``last_run_at`` reset on a schedule change (cron or timezone) or on an edit to what a
#: ``once`` job dispatches, the
#: ``auto_disabled_at`` / ``consecutive_failures`` / ``last_error`` reset on a
#: change to what the job dispatches, and the ``disabled_at`` reset when the
#: file says ``enabled = true``, which retracts a ``!cron disable``. All three
#: are appended to the SET clause at their own sites so they read as the
#: deliberate exceptions they are.
DAEMON_OWNED_COLUMNS = frozenset({
    "last_run_at",
    "last_success_at",
    "consecutive_failures",
    "last_error",
    # The scheduler's own disable. CRON.md has no way to express it, which is
    # correct: it is not the user's fact to state. The sync writes it in one
    # place only — clearing it when the user edits what the job dispatches, at
    # its own site below.
    "auto_disabled_at",
    # The `!cron disable` verb's own record (ISSUE-392). Filed here rather
    # than beside `enabled` because these sets are about who wins on a sync
    # tick and not about who may write a column: CRON.md has no way to say
    # "the verb did this", so the sync must not write it from the file. It
    # clears it in one place — with `enabled = 1`, at its own site below —
    # because a running job carrying a disable stamp is a lie to whoever reads
    # the column next. A file-authored disable is deliberately *not* stamped:
    # that fact is already recorded in the file.
    "disabled_at",
    # Why the entry does not load. The sync writes it for an entry the file states and
    # the parser refused, and clears it when the entry loads.
    "file_error",
})

#: Row identity, never updated. ``user_id`` and ``name`` are written once at
#: insert; ``id`` and ``created_at`` come from the schema's own defaults.
IDENTITY_COLUMNS = frozenset({"id", "user_id", "name", "created_at"})

#: A change to one of these in CRON.md lifts a scheduler suspension — the user
#: has edited what the job actually runs, which is the plausible shape of a
#: fix. Deliberately narrower than ``FILE_OWNED_COLUMNS``; see the site in
#: :func:`sync_cron_jobs_to_db`. Each name is both a column and the
#: ``ScheduledJob`` attribute holding it, which is how the comparison there
#: reads them off the existing row.
#:
#: ``brain`` is outside it by decision, not by omission. The counter-argument
#: is real — a job suspended because its pinned brain is unavailable is the
#: case where changing the pin *is* the remedy — but ``model`` and ``effort``
#: are already outside for the same reason, and "what the job runs" is a rule
#: a reader can hold where "what the job runs, plus brain, but not model" is
#: not. ``!cron enable`` remains the documented remedy and the inbox already
#: raises the suspension.
_SUSPENSION_CLEARING_COLUMNS = (
    "cron_expression",
    "prompt",
    "command",
    "skill",
    "skill_args",
    "precheck",
)


def _file_owned_values(
    fj: "CronJob",
    cmd_val: str | None,
    skill_val: str | None,
    skill_args_val: str | None,
    brain_val: str | None,
    provider_val: str | None = None,
) -> dict[str, object]:
    """What the file now says, for every column CRON.md authors.

    The keys are exactly ``FILE_OWNED_COLUMNS``, which
    ``test_every_file_owned_column_has_a_value`` is what holds: the sync
    projects this mapping through that set, so a column declared there and
    missing here is a ``KeyError`` rather than a column silently written as
    NULL. That is a test-time guarantee, not a runtime one — at runtime the
    scheduler's per-user ``except`` would swallow it into one log line.

    ``brain_val`` takes the same *shape* as ``cmd_val`` / ``skill_val`` — a
    parameter rather than a read off ``fj`` — for a different reason. Those
    three come from a shared resolver; this one depends on ``is_admin``, which
    this function does not receive.
    """
    return {
        "cron_expression": fj.cron,
        "timezone": stored_timezone(fj),
        "prompt": fj.prompt,
        "command": cmd_val,
        "skill": skill_val,
        "skill_args": skill_args_val,
        "conversation_token": fj.room or None,
        "output_target": fj.target or None,
        # The file is authoritative for enabled state, symmetrically:
        # file false -> 0, file true -> 1.
        "enabled": 1 if fj.enabled else 0,
        "silent_unless_action": 1 if fj.silent_unless_action else 0,
        "skip_log_channel": 1 if fj.skip_log_channel else 0,
        "once": 1 if fj.once else 0,
        "model": None if fj.model_refused else (_stored_model(fj, provider_val)[0] or None),
        "effort": fj.effort or None,
        # Already gated by `fj_brain_or_none` at the call site — a non-admin's
        # pin arrives here as None and is written as NULL like any other
        # cleared field, rather than surviving by omission.
        "brain": brain_val,
        # Gated like `brain` (`fj_provider_or_none`); an admin's `provider/id`
        # in `model` may name it too (D22).
        "provider": None if fj.model_refused else _stored_model(fj, provider_val)[1],
        "publish_shared_kv": fj.publish_shared_kv or None,
        "publish_shared_kv_trusted": 1 if fj.publish_shared_kv_trusted else 0,
        "reach": fj.reach or egress.REACH_UNSTATED,
        "egress_request": json.dumps(list(fj.egress)) if fj.egress else None,
        "send_mail": fj.send_mail,
        "precheck": fj.precheck,
        "mail_posture": fj.mail_posture,
    }


def _stored_model(fj: "CronJob", provider_val: str | None) -> tuple[str, str | None]:
    """``(model, provider)`` the row stores for ``fj``: the split made at
    parse, with the owner's authority (a non-admin's never names a provider,
    since `select_for_person` refuses that), else the model as written beside
    ``provider_val``."""
    if fj.model_split is not None:
        return fj.model_split
    return fj.model, provider_val


def _room_refusals(conn, config, user_id: str, file_jobs: list[CronJob]) -> dict[str, str]:
    """Job name -> why its rooms are refused, for the jobs whose `room` or
    target names a room the user is not in."""
    from .transport.route_checks import RouteRefused, refuse_unjoined_rooms

    refused: dict[str, str] = {}
    for fj in file_jobs:
        try:
            refuse_unjoined_rooms(conn, config, user_id, fj.room, fj.target)
        except RouteRefused as exc:
            refused[fj.name] = str(exc)
    return refused


#: `file_error` of a job the file no longer names beside an entry with no readable name.
_MAY_BE_THIS_JOB = (
    "An entry in CRON.md has no name that can be read, and it may be this job's"
)


def sync_cron_jobs_to_db(
    conn,
    user_id: str,
    file_jobs: list[CronJob],
    *,
    is_admin: bool = True,
    unread_names: frozenset[str] = frozenset(),
    held: dict[str, str] | None = None,
    unnamed: bool = False,
    unread_jobs: "tuple[CronJob, ...]" = (),
    ceiling: str = "limited",
    config=None,
    file_digest: str | None = None,
) -> list[str]:
    """
    Sync CRON.md job definitions into the scheduled_jobs DB table.

    Returns the egress subjects with a new refusal row, for the caller to hand to
    `rooms.egress.raise_refused_bell` once this has committed.

    - New jobs are inserted
    - Existing jobs have definition fields updated (preserving state fields)
    - Orphaned DB jobs (not in file) are deleted
    - enabled logic: file is authoritative (symmetric: file false → DB 0, file true → DB 1)
    - a scheduler suspension (``auto_disabled_at``) survives every tick, and is
      lifted — with the failure count — only when the file changes what the job
      dispatches
    - command-type jobs are rejected for non-admin users (arbitrary user
      shell-command tasks must remain admin-only)
    - a new job has no egress grants; an edit to what it dispatches drops its
      `open:` and `public:` approvals; a removed job takes its rows with it; and
      `reach` and `egress` ask the owner for what ``ceiling``, the deployment's
      `scheduled_job_max_unapproved`, does not cover, and grant nothing
      (`_sync_job_approvals`)
    - ``unread_names`` are jobs whose `prompt_file` could not be read this tick:
      kept, not orphaned
    - ``held`` are entries that name a job and do not load, with why: the row keeps its
      state and its approvals and does not run until the entry loads (#1387)
    - ``unnamed`` says an entry's name could not be read: a job the file does not name may
      be that one, so it is held the same way rather than deleted
    - ``unread_jobs`` are what the entries in ``unread_names`` state of access: less than
      the row has takes effect, more waits for the whole entry
    - a job whose `room` or a room in its `target` is not one the user is a
      current member of is dropped like a disallowed command, row and all
      (`route_checks.refuse_unjoined_rooms`, #979); ``config`` supplies the
      user's provisioned Talk channels to that check
    - ``file_digest`` is `content_digest` of the text ``file_jobs`` were parsed
      from, written on each declared request this call files first, so a web
      chat task that left the same text can show the card for it (#1336)

    Both write paths name exactly ``FILE_OWNED_COLUMNS``, so the daemon's
    state columns are left alone rather than surviving by omission.
    """
    # Constant per call; sorted only so the generated clauses are stable.
    from istota.briefings.group_migrate import publisher_retired

    file_columns = sorted(FILE_OWNED_COLUMNS)
    db_jobs = db.get_user_scheduled_jobs(conn, user_id)
    # Module-managed jobs are owned by their integration (see jobs.py in the
    # respective module package); CRON.md must not touch them.
    db_jobs = [j for j in db_jobs if not j.name.startswith(_MODULE_JOB_PREFIX)]
    db_by_name = {j.name: j for j in db_jobs}
    room_refused = _room_refusals(conn, config, user_id, file_jobs)
    file_names = {
        j.name for j in file_jobs
        if not fj_is_disallowed_command(j, is_admin) and j.name not in room_refused
    }
    held = dict(held or {})
    if unnamed:
        stated = file_names | unread_names | {fj.name for fj in file_jobs}
        for job in db_jobs:
            if job.name not in stated:
                held.setdefault(job.name, _MAY_BE_THIS_JOB)
    file_names |= unread_names | held.keys()
    refused_subjects: list[str] = []

    for fj in file_jobs:
        if fj.name.startswith(_MODULE_JOB_PREFIX):
            logger.warning(
                "Skipping CRON.md job '%s' for %s: '%s' prefix is reserved",
                fj.name, user_id, _MODULE_JOB_PREFIX,
            )
            continue
        if fj_is_disallowed_command(fj, is_admin):
            logger.warning(
                "Skipping CRON.md job '%s' for %s: a shell command or precheck is admin-only",
                fj.name, user_id,
            )
            continue
        if fj.name in room_refused:
            logger.warning(
                "Skipping CRON.md job '%s' for %s: %s",
                fj.name, user_id, room_refused[fj.name],
            )
            continue
        cmd_val, skill_val, skill_args_val = _resolve_job_dispatch(fj)
        brain_val = fj_brain_or_none(fj, is_admin)
        if fj.brain and brain_val is None:
            logger.warning(
                "Dropping brain pin %r on CRON.md job '%s' for %s: pinning a "
                "brain is admin-only; the job will run the configured brain",
                fj.brain, fj.name, user_id,
            )
        provider_val = fj_provider_or_none(fj, is_admin)
        if fj.provider and provider_val is None:
            logger.warning(
                "Dropping provider %r on CRON.md job '%s' for %s: choosing a "
                "provider is admin-only; the job will run native's default",
                fj.provider, fj.name, user_id,
            )
        # The definition, as the file now states it. Both paths below write
        # exactly the file-owned columns and name no other, which is what
        # leaves the daemon's state columns alone.
        file_values = _file_owned_values(
            fj, cmd_val, skill_val, skill_args_val, brain_val, provider_val,
        )
        if publisher_retired(conn, user_id, fj.name):
            file_values["enabled"] = 0
        existing = db_by_name.get(fj.name)
        if existing:
            file_values["egress_request"] = _declared_with_unread(conn, user_id, fj, existing)
        if _sync_job_approvals(
            conn, user_id, fj, existing, file_values, ceiling, file_digest=file_digest,
            broker=config is None or config.security.credential_broker.enabled,
        ):
            refused_subjects.append(egress.cron_subject(fj.name))
        missed = None
        if fj.once and file_values["enabled"] and (
            existing is None
            or fj.cron != existing.cron_expression
            or file_values["timezone"] != existing.timezone
        ):
            missed = _missed_once_slot(conn, config, user_id, fj, file_values)
        # What the row counts from: the minute before a slot that is still to run.
        backdated = _utc_text(missed - timedelta(minutes=1)) if missed else None
        if existing:
            # Update definition fields, preserve state
            updates = {col: file_values[col] for col in file_columns}

            # Reset last_run_at when the schedule moves, its expression or the
            # zone it is read in, so past slots in the new one are not caught up.
            moved = []
            if fj.cron != existing.cron_expression:
                moved.append(f"cron {existing.cron_expression!r} -> {fj.cron!r}")
            if file_values["timezone"] != existing.timezone:
                moved.append(
                    f"timezone {existing.timezone!r} -> {file_values['timezone']!r}"
                )
            schedule_changed = bool(moved)
            if schedule_changed:
                logger.info(
                    "Schedule changed for job '%s' (user %s): %s, resetting last_run_at",
                    fj.name, user_id, "; ".join(moved),
                )

            # An edit to what the job *dispatches* lifts a suspension. Without
            # this the split is a worse trap than the bug it fixes: today a
            # user whose job is failing edits the prompt and it runs again on
            # the next tick, because the suspension never held. After the
            # split it would stay suspended silently, and the only way out
            # would be a chat verb they may not know exists.
            #
            # These five fields and no others. Changing `target`, `room`,
            # `model`, `effort`, `brain` or a flag is not plausibly a fix for a
            # job that is failing, and a rule keyed on the dispatch fields is
            # one a reader can hold without consulting the frozenset. See the
            # note on `brain` at the frozenset for the one arguable case.
            #
            # Ungated on the row's current state, deliberately, because the
            # edit is visible for exactly one tick: this same UPDATE writes the
            # file's values into the row, so on every later tick the two agree
            # and there is no change left to read. Gating on
            # `existing.auto_disabled_at` therefore loses the edit whenever the
            # suspension lands *after* the tick that carried it — an ordinary
            # sequence, not a tight race, since a task queued against the old
            # definition can be in flight for minutes: the user fixes the
            # prompt, the sync writes it, the old run posts failure N, the job
            # suspends on evidence from a definition that no longer exists, and
            # the documented remedy is spent. Clearing an already-NULL column
            # is a no-op, and clearing a suspension written between this read
            # and this write is the right answer for the same reason.
            #
            # The failure count goes with it. The other two lifts both zero it
            # (`enable_scheduled_job`, `reset_scheduled_job_failures`) and
            # leaving it would make this one nominal: a job resumed at
            # `consecutive_failures = max` is re-suspended by its first bad run
            # afterwards, so the user gets one attempt rather than a working
            # job. The counter is a count of failures against a definition the
            # file no longer contains.
            changed_dispatch = [
                col for col in _SUSPENSION_CLEARING_COLUMNS
                if file_values[col] != getattr(existing, col)
            ]
            # A dated `once` job is suspended by a single run, so a new time lifts that
            # too, also one its `timezone` gives it, and so does taking `once` out.
            lifted = bool(changed_dispatch) or bool(
                existing.once and (schedule_changed or not fj.once)
            )
            if changed_dispatch and existing.auto_disabled_at:
                logger.info(
                    "Lifting suspension on job '%s' (user %s): %s changed in "
                    "CRON.md (suspended at %s)",
                    fj.name, user_id, ", ".join(changed_dispatch),
                    existing.auto_disabled_at,
                )

            if (
                skill_val
                and existing.command
                and not existing.skill
            ):
                logger.info(
                    "Promoting CRON.md job '%s' (user %s) from command-task "
                    "to skill-task: skill=%s",
                    fj.name, user_id, skill_val,
                )

            set_parts = [f"{k} = ?" for k in updates]
            set_parts.append("file_error = NULL")
            values = list(updates.values())
            if backdated:
                set_parts.append("last_run_at = NULL")
                set_parts.append("created_at = ?")
                values.append(backdated)
            elif schedule_changed:
                set_parts.append("last_run_at = datetime('now')")
            elif fj.once and existing.once and egress.task_text_digest(
                file_values,
            ) != egress.task_text_digest(
                {column: getattr(existing, column) for column in egress.TASK_TEXT_COLUMNS},
            ):
                # The slot an earlier occurrence spent was not spent on this text. A
                # dated `once` job would otherwise next come due in a year (#920).
                set_parts.append("last_run_at = NULL")
            if file_values["enabled"]:
                # The third deliberate exception, and a reset rather than a
                # value out of the file: `disabled_at` records that the
                # `!cron disable` verb switched this job off, so a file that
                # now says `enabled = true` has retracted it. Leaving the
                # stamp on a running job would misreport who last stopped it.
                # Unconditional because clearing an already-NULL column is a
                # no-op, which is cheaper than reading the row to find out.
                set_parts.append("disabled_at = NULL")
            if lifted:
                set_parts.append("auto_disabled_at = NULL")
                set_parts.append("consecutive_failures = 0")
                set_parts.append("last_error = NULL")
            if (file_values["enabled"] and not existing.enabled) or (
                lifted and existing.auto_disabled_at
            ):
                # Back on after a stop: from now, not from the backlog.
                from istota.mail import watch
                watch.forget_job_cursors(conn, user_id, existing.id)
            set_clause = ", ".join(set_parts)
            values.append(existing.id)
            conn.execute(
                f"UPDATE scheduled_jobs SET {set_clause} WHERE id = ?",
                values,
            )
        else:
            if skill_val:
                logger.info(
                    "Inserting CRON.md job '%s' (user %s) as skill-task: skill=%s",
                    fj.name, user_id, skill_val,
                )
            # Insert new job: identity, then every file-owned column. The
            # daemon-owned columns take their schema defaults.
            columns = ["user_id", "name", *file_columns]
            values = [user_id, fj.name, *(file_values[col] for col in file_columns)]
            if backdated:
                columns.append("created_at")
                values.append(backdated)
            placeholders = ", ".join("?" for _ in columns)
            conn.execute(
                f"""INSERT INTO scheduled_jobs ({", ".join(columns)})
                    VALUES ({placeholders})""",
                values,
            )

    for fj in unread_jobs:
        if fj.name in db_by_name:
            _narrow_unread_job(conn, user_id, fj, db_by_name[fj.name], ceiling)

    for db_job in db_jobs:
        why = held.get(db_job.name)
        if why and why != db_job.file_error:
            conn.execute(
                "UPDATE scheduled_jobs SET file_error = ? WHERE id = ?", (why, db_job.id),
            )
            logger.warning(
                "Holding scheduled job '%s' for user %s: its CRON.md entry does not load",
                db_job.name, user_id,
            )

    # Delete orphaned DB jobs (not in file)
    for db_job in db_jobs:
        if db_job.name not in file_names:
            db.delete_scheduled_job(conn, db_job.id)
            logger.info(
                "Removed orphaned scheduled job '%s' for user %s",
                db_job.name, user_id,
            )

    conn.commit()
    return refused_subjects


#: The next time of a dated cron (`30 14 17 2 *`) read after its minute, or of one that
#: has run, is a year away less at most this margin.
ONCE_FAR_AHEAD = timedelta(days=330)


def once_grace(config) -> timedelta:
    """How long after its minute a `once` job the file has only just stated still runs.

    An hour (`tree_watch.HEAL_SECONDS`), the longest a save can go unread, or the
    operator's own limit on late runs where that is shorter.
    """
    from .nextcloud.tree_watch import HEAL_SECONDS  # noqa: PLC0415 - import cycle

    grace = timedelta(seconds=HEAL_SECONDS)
    limit = config.scheduler.cron_max_staleness_minutes
    return min(grace, timedelta(minutes=limit)) if limit > 0 else grace


def _utc_text(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _job_zone(conn, config, user_id: str, stored: str | None) -> ZoneInfo:
    name = job_timezone_name(stored, config.resolve_user_timezone(user_id, conn=conn))
    return ZoneInfo(name if is_valid_timezone(name) else "UTC")


def comes_round_in_a_year(cron: str, now: datetime, zone: ZoneInfo) -> datetime | None:
    """The cron's next time when that is `ONCE_FAR_AHEAD` or more away, else None. Also
    None for a cron that never comes due."""
    try:
        due = next_fire_after(cron, now, zone)
    except Exception:  # noqa: BLE001
        return None
    return due if due - now >= ONCE_FAR_AHEAD else None


def _missed_once_slot(conn, config, user_id: str, fj: CronJob, file_values: dict) -> datetime | None:
    """The slot of a dated `once` job that passed shortly before this read, if it is
    still to run (#1388): the same text was not queued at or after it, nor run by hand
    within the grace before it, which is what a finished job saved again looks like."""
    if config is None:
        return None
    now = datetime.now(timezone.utc)
    zone = _job_zone(conn, config, user_id, file_values["timezone"])
    if comes_round_in_a_year(fj.cron, now, zone) is None:
        return None
    slot = last_fire_at_or_before(fj.cron, now, zone)
    if slot is None or now - slot > once_grace(config):
        return None
    texts = {egress.task_text_digest(file_values)}
    if fj.precheck:
        texts.add(egress.task_text_digest(
            {"prompt": "", "command": fj.precheck, "skill": None, "skill_args": None},
        ))
    rows = conn.execute(
        "SELECT prompt, command, skill, skill_args FROM tasks "
        "WHERE user_id = ? AND source_type = 'scheduled' AND (created_at >= ? "
        "OR (created_at >= ? AND status NOT IN ('failed', 'cancelled')))",
        (user_id, _utc_text(slot), _utc_text(slot - once_grace(config))),
    )
    if any(egress.task_text_digest(row) in texts for row in rows):
        return None
    logger.info(
        "One-time job '%s' (user %s) was read %d min after its time; it runs now",
        fj.name, user_id, (now - slot).total_seconds() // 60,
    )
    return slot


def once_jobs_a_year_away(conn, config, user_id: str, jobs: list[CronJob]) -> list[str]:
    """A sentence per `once` job whose next time is about a year off: a time that had
    passed when it was read, or a date meant that far ahead. The job keeps waiting.
    Asked of the table too, so one that is due now, under way or finished is not named.
    """
    now = datetime.now(timezone.utc)
    found = []
    for job in jobs:
        if not job.once or not job.enabled:
            continue
        stored = stored_timezone(job)
        zone = _job_zone(conn, config, user_id, stored)
        due = comes_round_in_a_year(job.cron, now, zone)
        if due is None:
            continue
        row = db.get_scheduled_job_by_name(conn, user_id, job.name)
        if row is None or (row.cron_expression, row.timezone) != (job.cron, stored):
            slot = last_fire_at_or_before(job.cron, now, zone)
            if slot is not None and now - slot <= once_grace(config):
                continue
        else:
            base = datetime.fromisoformat(row.last_run_at or row.created_at).replace(
                tzinfo=timezone.utc,
            )
            if (
                row.auto_disabled_at
                or next_fire_after(job.cron, base, zone) <= now
                or db.count_inflight_tasks_for_scheduled_job(conn, row.id)
            ):
                continue
        found.append(
            f"One-time job '{job.name}' next comes due on "
            f"{due.astimezone(zone):%Y-%m-%d at %H:%M}, about a year from now. If its "
            "time has just passed, give it a new one"
        )
    return found


def slot_instants(wall: datetime, zone: ZoneInfo) -> list[datetime]:
    """The UTC instants a naive wall-clock time in `zone` names, earliest first.

    One for an ordinary time, two for a time in a fall-back's repeated hour, and
    for a time in a spring-forward gap, which never happens, the instant the clock
    jumped past it.
    """
    first = wall.replace(tzinfo=zone, fold=0)
    second = wall.replace(tzinfo=zone, fold=1)
    if first.utcoffset() == second.utcoffset():
        return [first.astimezone(timezone.utc)]
    if _wall_exists(wall, zone):
        return sorted([first.astimezone(timezone.utc), second.astimezone(timezone.utc)])
    after_gap = wall.replace(second=0, microsecond=0)
    while not _wall_exists(after_gap, zone):
        after_gap += timedelta(minutes=1)
    return [after_gap.replace(tzinfo=zone).astimezone(timezone.utc)]


def _wall_exists(wall: datetime, zone: ZoneInfo) -> bool:
    there = wall.replace(tzinfo=zone).astimezone(timezone.utc).astimezone(zone)
    return there.replace(tzinfo=None) == wall


def day_start(now: datetime, zone: ZoneInfo) -> datetime:
    """The base for a cron that has never run: local midnight of `now`'s day as a
    UTC instant, so a 00:00 slot is tomorrow's. Where midnight falls in a
    spring-forward gap it is just before the jump, so a slot in the gap still runs.
    """
    midnight = now.astimezone(zone).replace(
        hour=0, minute=0, second=0, microsecond=0, tzinfo=None,
    )
    start = slot_instants(midnight, zone)[0]
    if not _wall_exists(midnight, zone):
        start -= timedelta(microseconds=1)
    return start


def next_fire_after(cron: str, after: datetime, zone: ZoneInfo) -> datetime:
    """The first instant, in UTC, after the aware instant `after` at which `cron`
    comes due in `zone`.

    croniter walks naive wall-clock times, because given aware ones it double-fires
    across a DST change (ISSUE-14); `slot_instants` then places each slot in real
    time. A slot in a spring-forward gap comes due at the jump. In a fall-back's
    repeated hour a cron that runs every hour runs in both passes, as cron does,
    and any other runs in the first pass only.
    """
    local = after.astimezone(zone)
    wall = local.replace(tzinfo=None)
    every_hour = croniter(cron).expanded[1] == ["*"]
    start = wall
    if every_hour:
        # In the first pass of a repeated hour, slots behind `wall` come round again.
        repeat = local.utcoffset() - local.replace(fold=1).utcoffset()
        if repeat > timedelta(0):
            start = wall - repeat
    # Wall order is not real order inside a repeated hour, so take the earliest
    # instant among those slots and the first slot past `wall`.
    earliest = None
    slots = croniter(cron, start)
    while True:
        slot = slots.get_next(datetime)
        instants = slot_instants(slot, zone)
        if not every_hour:
            instants = instants[:1]
        for instant in instants:
            if instant > after and (earliest is None or instant < earliest):
                earliest = instant
        if slot > wall and earliest is not None:
            return earliest


def last_fire_at_or_before(cron: str, at: datetime, zone: ZoneInfo) -> datetime | None:
    """The latest instant, in UTC, at or before the aware instant `at` at which
    `cron` came due in `zone`, by `next_fire_after`'s rule.

    The walk starts from a wall slot at least two hours behind `at`'s wall clock,
    which is behind `at` in real time across any ordinary DST change, and goes
    forward from there, so it visits each fire in between in real order.
    """
    wall = at.astimezone(zone).replace(tzinfo=None)
    try:
        earlier = croniter(cron, wall - timedelta(hours=2)).get_prev(datetime)
    except CroniterBadDateError:
        # A cron that names a year may have no time behind it. One with no time ahead
        # either never comes due, and this raises for the caller to report.
        next_fire_after(cron, at, zone)
        return None
    fire = next_fire_after(cron, slot_instants(earlier, zone)[0] - timedelta(microseconds=1), zone)
    latest = None
    while fire <= at:
        latest = fire
        fire = next_fire_after(cron, fire, zone)
    return latest


def next_fire(cron: str, timezone_name: str) -> str | None:
    """The next time a cron comes round, as ISO 8601 with its offset, or None if it does
    not parse. A zone that will not load reads as UTC, as the scheduler's loops do."""
    try:
        zone = ZoneInfo(timezone_name)
    except Exception:  # noqa: BLE001
        zone = ZoneInfo("UTC")
    try:
        fire = next_fire_after(cron, datetime.now(timezone.utc), zone)
    except Exception:  # noqa: BLE001
        return None
    return fire.astimezone(zone).isoformat()


def job_next_run(
    cron_expression: str, stored_timezone: str | None, run_state: str, user_timezone: str,
) -> str | None:
    """When a stored job row next fires, or None if the scheduler is not firing it.

    The scheduler reads the row, so the next run pairs the row's cron with the row's
    zone; a save the sync has not reached yet is not mixed into it. The jobs page and
    the chat card both show this.
    """
    if run_state != egress.JOB_RUNNING:
        return None
    if stored_timezone is not None and not is_valid_timezone(stored_timezone):
        # The scheduler skips a job whose own zone does not load; `next_fire` would read it as UTC.
        return None
    return next_fire(cron_expression, job_timezone_name(stored_timezone, user_timezone))


def _declared_with_unread(conn, user_id: str, fj: "CronJob", existing) -> str | None:
    """The requests the row stores: what the file declares, plus each approved entry the
    row already held that the file may still name, because its list did not read whole or
    the entry is refused for now. Without them that entry's removal, once the list
    reads, would not be seen and its approval would outlive it."""
    grants = egress.grants_for(conn, user_id, egress.cron_subject(fj.name))
    held = [
        entry for entry in egress.declared_entries(existing.egress_request)
        if entry not in fj.egress and _still_approved(grants, entry)
        and (fj.egress_problem or entry in fj.egress_kept)
    ]
    entries = [*fj.egress, *held]
    return json.dumps(entries) if entries else None


def _still_approved(grants: frozenset[str], entry: str) -> bool:
    """Whether any approval of this entry is held, whatever text a credential's names."""
    name = egress.requested_credential(entry)
    if name is None:
        return entry in grants
    return any(grant.startswith("credential:") and grant.endswith(f":{name}") for grant in grants)


def _narrow_unread_job(conn, user_id: str, fj: "CronJob", existing, ceiling: str) -> None:
    """Access the file takes off a job whose `prompt_file` did not read (#1386). The row
    keeps running its old text, so less access cannot wait for the file to come back."""
    subject = egress.cron_subject(fj.name)
    reach = fj.reach or egress.REACH_UNSTATED
    asks_less = reach == egress.REACH_UNSTATED or not any(
        egress.reach_permits(reach, kind) and not egress.reach_permits(existing.reach, kind)
        for kind in egress.ACCESS_REQUESTS
    )
    if not fj.reach_problem and reach != existing.reach and asks_less:
        for kind in egress.drop_unasked_access(conn, user_id, subject, reach, existing.reach):
            egress.clear_refused(conn, user_id, subject, kind)
        order = [egress.REACH_LIMITED, egress.POSTURE_PUBLIC, egress.REACH_FULL]
        before, now = (
            egress.unapproved_reach(value, ceiling) for value in (existing.reach, reach)
        )
        # Asking for less can still get more unasked: `public` in place of an approved
        # `full`. That waits for the whole entry, and the job runs limited.
        if order.index(now) <= order.index(before):
            conn.execute("UPDATE scheduled_jobs SET reach = ? WHERE id = ?", (reach, existing.id))
            egress.narrow_queued(conn, existing.id, now)
    still = egress.declared_entries(_declared_with_unread(conn, user_id, fj, existing))
    entries = [e for e in egress.declared_entries(existing.egress_request) if e in still]
    request = json.dumps(entries) if entries else None
    if request != existing.egress_request:
        egress.sync_declared(
            conn, user_id, subject, request, existing.egress_request, ask=False,
        )
        conn.execute(
            "UPDATE scheduled_jobs SET egress_request = ? WHERE id = ?", (request, existing.id),
        )


def _sync_job_approvals(
    conn, user_id: str, fj: "CronJob", existing, file_values: dict[str, object],
    ceiling: str = "limited", *, file_digest: str | None = None, broker: bool = True,
) -> bool:
    """What this tick's edit does to a job's egress grants. True if it asked the
    owner something new.

    Compared against the row before the sync's own write, so an edit is seen on
    the one tick it is visible. A `reach` the ceiling does not cover is asked whenever
    no row holds it, so the request returns if the ceiling narrows; a dismissed row is
    a row, so a dismissed request stays dismissed. A row just inserted starts from
    nothing, whatever an earlier job of that name left behind.

    An edit whose new text already holds its grant asks nothing: the owner kept the
    approval when saving on the page, which may land on either side of this tick.

    An approval wider than the file's `reach` goes, whatever the text did (#1386), so
    restoring the old `reach` asks again. A `reach` that could not be read runs the job
    limited and takes nothing off it: `egress.reach_permits` holds the approval back
    while the row says `limited`, and it counts again once the typo is corrected.
    """
    from istota.notifications.resolvers import egress_refused

    subject = egress.cron_subject(fj.name)
    digest = egress.job_digest(file_values)
    old: dict[str, object] = {}
    approved_old_text = {}
    if existing is None:
        egress.forget_subject(conn, user_id, subject)
        dropped: list[str] = []
        text_changed = True
        old_request = None
    else:
        old_request = egress.REACH_REQUESTS.get(existing.reach)
        old = {column: getattr(existing, column) for column in egress.DIGEST_COLUMNS}
        old_digest = egress.job_digest(old)
        text_changed = old_digest != digest
        dropped = []
        if text_changed:
            approved_old_text = egress.approvals_of_text(conn, user_id, subject, old_digest)
            dropped = egress.drop_job_approvals(conn, user_id, subject, keep_digest=digest)
            egress.note_text_changed(conn, user_id, subject)
    request = egress.REACH_REQUESTS.get(fj.reach)
    runs_as = egress.unapproved_reach(fj.reach, ceiling)
    closed: tuple[str, ...] = ()
    if existing is not None and file_values["reach"] != existing.reach:
        egress.narrow_queued(conn, existing.id, runs_as)
    if existing is not None and not fj.reach_problem:
        closed = egress.drop_unasked_access(
            conn, user_id, subject, file_values["reach"], existing.reach,
        )
    if (
        old_request and old_request != request
        and (old_request in closed or old_request not in dropped)
    ):
        egress.clear_refused(conn, user_id, subject, old_request)
    # The deployment covers it: nothing is left to ask, whatever an edit or an earlier
    # tick did.
    covered = egress.REACH_REQUESTS.get(runs_as)
    barred = egress.credential_bar({**file_values, "name": fj.name}) is not None
    if barred:
        egress.end_credentials(conn, user_id, subject)
    elif not broker:
        egress.clear_credential_requests(conn, user_id, subject)
    asks_credentials = broker and not barred
    taken_out = set(
        egress.declared_entries(existing.egress_request) if existing is not None else (),
    ).difference(egress.declared_entries(file_values["egress_request"]))
    grants = egress.grants_for(conn, user_id, subject)
    ask = [
        entry for entry in dropped
        if entry != covered and f"{entry}:{digest}" not in grants
        and entry not in closed and egress.reach_permits(fj.reach, entry)
        and not (egress.requested_credential(entry) and (not asks_credentials or entry in taken_out))
    ]
    if covered:
        egress.clear_refused(conn, user_id, subject, covered)
    if request and request != covered and request not in ask:
        rows = {row["entry"] for row in egress.list_refused(conn, user_id, subject)}
        if (
            f"{request}:{digest}" not in grants
            and (text_changed or request not in rows)
        ):
            ask.append(request)
    # The mail request, apart from access: asked only while the job runs limited, where
    # its mail would otherwise all be held. A job with open egress already follows the
    # owner's setting, so there the request is moot and its row goes.
    mail = egress.MAIL_REQUEST
    asks_mail = (
        fj.send_mail == egress.SEND_MAIL_POLICY
        and runs_as == egress.REACH_LIMITED
        and egress.job_state(grants, file_values) == egress.REACH_LIMITED
    )
    if not asks_mail:
        if mail in ask:
            ask.remove(mail)
        egress.clear_refused(conn, user_id, subject, mail)
    elif mail not in ask and f"{mail}:{digest}" not in grants:
        rows = {row["entry"] for row in egress.list_refused(conn, user_id, subject)}
        if text_changed or mail not in rows:
            ask.append(mail)
    for entry in ask:
        egress.note_refused(
            conn, user_id, subject, entry, reopen=True,
            origin=(
                egress.ORIGIN_DECLARED
                if entry in egress.JOB_REQUESTS or entry in fj.egress else egress.ORIGIN_RUNTIME
            ),
            file_digest=file_digest,
        )
        if entry in approved_old_text:
            egress.record_dropped_approval(
                conn, user_id, subject, entry, old, approved_old_text[entry],
            )
    declared_new = egress.sync_declared(
        conn, user_id, subject, file_values["egress_request"],
        existing.egress_request if existing is not None else None,
        ask=runs_as == egress.REACH_LIMITED,
        ask_credentials=asks_credentials,
        digest=digest,
        file_digest=file_digest,
    )
    egress_refused.resolve_if_settled(conn, user_id, subject, by="system")
    return bool(ask) or declared_new


def migrate_db_jobs_to_file(conn, config, user_id: str, overwrite: bool = False) -> bool:
    """
    Generate CRON.md from existing DB jobs (one-time migration).

    Args:
        overwrite: If True, overwrite an existing file (used when file exists
                   but is empty/template-only while DB has real jobs).

    Returns True if a file was written — which now includes the write
    itself having succeeded, not just having been attempted.

    Under the file's lock, and the "absent or template" judgement is made again
    inside it: the sync decided to restore from a read taken outside the lock,
    and a web save of real jobs in between must not be overwritten by the
    table.
    """
    if not config.has_workspace:
        return False

    from .storage import resolve_user_config_dir  # noqa: PLC0415 - import cycle

    config_dir = resolve_user_config_dir(config, user_id)
    if config_dir is None:
        return False
    try:
        with text_files.file_lock(config, user_id, config_dir / "CRON.md"):
            return _migrate_db_jobs_locked(conn, config, user_id, config_dir, overwrite)
    except MemoryMdLocked:
        logger.warning("cron_md_write_refused user=%s reason=locked", user_id)
        return False
    except OSError as e:
        # The anchor could not be made or opened. False, never an exception:
        # the contract `remove_job_from_cron_md`'s caller depends on.
        logger.warning(
            "cron_md_write_refused user=%s reason=lock_unavailable errno=%s",
            user_id, e.errno,
        )
        return False


def _migrate_db_jobs_locked(conn, config, user_id: str, config_dir, overwrite: bool) -> bool:
    from .storage import user_config_file_lexists  # noqa: PLC0415 - import cycle

    if user_config_file_lexists(config, user_id, "CRON.md") is not False:
        if not overwrite:
            return False
        current = load_cron_document(config, user_id)
        if current is None or not current.is_template:
            return False

    db_jobs = db.get_user_scheduled_jobs(conn, user_id)
    # Module-managed jobs are owned by their integrations and must not be
    # serialized into CRON.md.
    db_jobs = [j for j in db_jobs if not j.name.startswith(_MODULE_JOB_PREFIX)]
    if not db_jobs:
        return False

    file_jobs = []
    for j in db_jobs:
        # Round-trip skill-task rows back to the CRON.md ``command:`` shape
        # operators write. ``sync_cron_jobs_to_db`` will re-parse and
        # re-promote them on the next sync — idempotent.
        cmd = j.command or ""
        if not cmd and j.skill:
            try:
                args = json.loads(j.skill_args or "[]")
            except (ValueError, TypeError):
                args = []
            if isinstance(args, list) and all(isinstance(a, str) for a in args):
                cmd = " ".join(
                    shlex.quote(t) for t in [_SKILL_CLI_NAME, j.skill, *args]
                )
        file_jobs.append(CronJob(
            name=j.name,
            cron=j.cron_expression,
            timezone=j.timezone or "",
            prompt=j.prompt,
            command=cmd,
            target=j.output_target or "",
            room=j.conversation_token or "",
            enabled=j.enabled,
            silent_unless_action=j.silent_unless_action,
            skip_log_channel=j.skip_log_channel,
            once=j.once,
            model=j.model or "",
            effort=j.effort or "",
            brain=j.brain or "",
            provider=j.provider or "",
            publish_shared_kv=j.publish_shared_kv or "",
            publish_shared_kv_trusted=bool(j.publish_shared_kv_trusted),
            reach="" if j.reach == egress.REACH_UNSTATED else j.reach,
            egress=egress.declared_entries(j.egress_request),
            send_mail=j.send_mail if j.send_mail in egress.SEND_MAIL_VALUES else egress.SEND_MAIL_HELD,
            precheck=j.precheck or "",
            mail_posture=j.mail_posture if j.mail_posture in MAIL_POSTURE_VALUES else "",
        ))

    if not _write_cron_md(config, user_id, file_jobs, conn=conn):
        return False
    logger.info(
        "Migrated %d DB scheduled job(s) to CRON.md for user %s",
        len(file_jobs), user_id,
    )
    return True


def _with_cron_md_lock(config, user_id: str, fn) -> bool:
    """Run a CRON.md read-modify-write under the file's lock. False if held.

    The read has to be inside the lock, not only the write: a web save landing
    between the two would otherwise be overwritten by a document built from
    the text it replaced.
    """
    from .storage import resolve_user_config_dir  # noqa: PLC0415 - import cycle

    config_dir = resolve_user_config_dir(config, user_id)
    if config_dir is None:
        return False
    try:
        with text_files.file_lock(config, user_id, config_dir / "CRON.md"):
            return fn()
    except MemoryMdLocked:
        logger.warning("cron_md_write_refused user=%s reason=locked", user_id)
        return False
    except OSError as e:
        # The anchor could not be made or opened. False, never an exception:
        # the contract `remove_job_from_cron_md`'s caller depends on.
        logger.warning(
            "cron_md_write_refused user=%s reason=lock_unavailable errno=%s",
            user_id, e.errno,
        )
        return False


def update_job_enabled_in_cron_md(
    config, user_id: str, job_name: str, enabled: bool, *, conn=None,
) -> bool:
    """
    Update a job's enabled state in the user's CRON.md file.

    Loads the document, updates the target job's enabled field, and splices
    the regenerated toml block back into it — so a user's own notes around
    the fence survive a ``!cron disable``.

    Returns True if the job was found **and the file now says so**: a refused
    or failed write is False, so a caller that reports success is reporting
    the file's state rather than its own intention (ISSUE-369).
    """
    if not config.has_workspace:
        return False
    return _with_cron_md_lock(
        config, user_id,
        lambda: _update_job_enabled_locked(config, user_id, job_name, enabled, conn),
    )


def _update_job_enabled_locked(config, user_id: str, job_name: str, enabled: bool, conn) -> bool:
    doc = load_cron_document(config, user_id)
    if doc is None or document_hides_jobs(doc):
        return False
    jobs = doc.jobs

    found = False
    for job in jobs:
        if job.name == job_name:
            job.enabled = enabled
            found = True
            break

    if not found:
        return False

    if not _write_cron_md(config, user_id, jobs, doc, conn=conn):
        return False
    logger.info(
        "%s job '%s' in CRON.md for user %s",
        "Enabled" if enabled else "Disabled", job_name, user_id,
    )
    return True


def update_job_reach_in_cron_md(config, user_id: str, job_name: str, reach: str) -> bool:
    """Set a job's `reach` in CRON.md. True only if the file now says so.

    False, with the file untouched, when an entry could not be read: the rewrite is
    built from the jobs that parsed, so it would delete a job with a typo or one whose
    `prompt_file` a mount fault hid, and this is a settings page, not an edit of the file.
    """
    if not config.has_workspace:
        return False
    return _with_cron_md_lock(
        config, user_id,
        lambda: _update_job_reach_locked(config, user_id, job_name, reach),
    )


def document_hides_jobs(doc: "CronDocument") -> bool:
    """Whether the file holds a job ``doc.jobs`` lacks. A rewrite is built from the jobs
    that parsed, so writing this document would delete that job from the file."""
    return bool(doc.skipped_entries or doc.refused_names or doc.unread_names)


def _update_job_reach_locked(config, user_id: str, job_name: str, reach: str) -> bool:
    doc = load_cron_document(config, user_id)
    if doc is None or document_hides_jobs(doc):
        return False
    for job in doc.jobs:
        if job.name == job_name:
            job.reach = reach
            job.reach_written = ""
            return _write_cron_md(config, user_id, doc.jobs, doc)
    return False


def remove_job_from_cron_md(config, user_id: str, job_name: str) -> bool:
    """
    Remove a job by name from the user's CRON.md file.

    Loads the document, filters out the named job, and splices the
    regenerated toml block back into it, leaving the rest of the file alone.
    Returns True if the job was found **and the file now says so**; a refused
    or failed write is False, like ``update_job_enabled_in_cron_md``.

    A file holding an entry that did not load is not rewritten from the jobs that
    parsed, which would delete that entry. Only the named job's table is cut out
    of the block (``_cut_job_from_block``). Refusing instead would leave a finished
    ``once`` job in the file, where the next sync re-creates its row and runs it
    again (ISSUE-917).

    **False, never an exception**, on every path. ``_write_cron_md`` states
    that contract and explains why it matters; ``remove_finished_once_job``
    shares this path, so it is restated here. The two steps in front of that
    call hold it too: ``load_cron_document`` returns ``None`` for every case the
    file cannot be read as one (its reader, ``storage.read_user_config_file``,
    logs a refusal rather than raising), and filtering the job list cannot fail.
    The scheduler's once-job caller runs after its write transaction has
    committed (ISSUE-387), so an exception here would leave the task recorded
    complete and its answer undelivered.
    """
    if not config.has_workspace:
        return False
    return _with_cron_md_lock(
        config, user_id, lambda: _remove_job_locked(config, user_id, job_name),
    )


def _entry_names_job(entry, job_name: str) -> bool:
    if not isinstance(entry, dict):
        return False
    name = entry.get("name")
    return isinstance(name, str) and name.strip() == job_name


def _is_blank_or_comment(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _cut_job_from_block(block: str, job_name: str) -> str | None:
    """``block`` without the named job's tables, everything else kept.

    None when the job is not there or the text cannot be split with certainty.
    Tables are found by their header lines, which a multi-line string can imitate,
    so the result is parsed back and must state exactly the same document minus
    those entries.

    A comment after a removed table stays. If the result states nothing it is
    empty, comments included: a block of only comments reads as the seeded template
    (``CronDocument.is_template``), and the sync would restore the file from the table.
    """
    data = tomli.loads(block)
    raw_jobs = data.get("jobs")
    if not isinstance(raw_jobs, list):
        return None
    if not any(_entry_names_job(entry, job_name) for entry in raw_jobs):
        return None

    lines = block.splitlines(keepends=True)
    headers = [i for i, line in enumerate(lines) if _JOBS_HEADER_RE.match(line)]
    if len(headers) != len(raw_jobs):
        return None
    ends = headers[1:] + [len(lines)]
    kept = lines[:headers[0]]
    for entry, start, end in zip(raw_jobs, headers, ends):
        if not _entry_names_job(entry, job_name):
            kept.extend(lines[start:end])
            continue
        table_end = end
        while table_end > start + 1 and _is_blank_or_comment(lines[table_end - 1]):
            table_end -= 1
        trailing = lines[table_end:end]
        if any(line.strip() for line in trailing):
            kept.extend(trailing)
    new_block = "".join(kept)

    expected = dict(data)
    expected["jobs"] = [e for e in raw_jobs if not _entry_names_job(e, job_name)]
    try:
        reparsed = tomli.loads(new_block)
    except Exception:
        return None
    reparsed.setdefault("jobs", [])
    if reparsed != expected:
        return None
    return new_block if reparsed != {"jobs": []} else ""


def _document_names_job(doc: "CronDocument", job_name: str) -> bool:
    """Whether the block states this job, loaded or not."""
    if doc.block is None:
        return False
    raw_jobs = tomli.loads(doc.block).get("jobs")
    return isinstance(raw_jobs, list) and any(
        _entry_names_job(entry, job_name) for entry in raw_jobs
    )


ONCE_REMOVED = "removed"
ONCE_EDITED = "edited"
ONCE_NOT_REMOVED = "not_removed"
ONCE_ABSENT = "absent"


def remove_finished_once_job(config, user_id: str, job_name: str, ran_text: str) -> str:
    """Take a finished ``once`` job out of CRON.md, unless its entry has been edited.

    ``ran_text`` is ``egress.task_text_digest`` of what the occurrence ran. An entry
    saying anything else is text that has not run, including an edit no sync has read
    yet, so it stays and the answer is ``ONCE_EDITED``. So does an entry no longer
    marked ``once``. A `prompt_file` that could not be read this tick says nothing about
    an edit, and is removed as before. Compared under the file's lock, so a save that
    takes the lock cannot land between this and the write.

    An entry that names the job and did not load is left in the file and answers
    ``ONCE_NOT_REMOVED``, because it may be an edit nobody can read yet. So does a file
    that could not be read or written.

    ``ONCE_ABSENT`` where the file, or its lack, shows the job is not listed. Never
    raises, as ``remove_job_from_cron_md`` does not.
    """
    from .storage import user_config_file_lexists  # noqa: PLC0415 - import cycle

    if not config.has_workspace:
        return ONCE_ABSENT
    outcome = ONCE_NOT_REMOVED

    def locked() -> bool:
        nonlocal outcome
        doc = load_cron_document(config, user_id)
        if doc is None:
            if user_config_file_lexists(config, user_id, "CRON.md") is False:
                outcome = ONCE_ABSENT
            return False
        job = next((j for j in doc.jobs if j.name == job_name), None)
        if job is None:
            if job_name not in doc.unread_names:
                if not _document_names_job(doc, job_name):
                    outcome = ONCE_ABSENT
                return False
        else:
            cmd_val, skill_val, skill_args_val = _resolve_job_dispatch(job)
            if not job.once or egress.task_text_digest(_file_owned_values(
                job, cmd_val, skill_val, skill_args_val, None,
            )) != ran_text:
                outcome = ONCE_EDITED
                return False
        if _remove_job_from_document(config, user_id, job_name, doc):
            outcome = ONCE_REMOVED
            return True
        return False

    _with_cron_md_lock(config, user_id, locked)
    return outcome


def _remove_job_locked(config, user_id: str, job_name: str) -> bool:
    doc = load_cron_document(config, user_id)
    if doc is None:
        return False
    return _remove_job_from_document(config, user_id, job_name, doc)


def _remove_job_from_document(config, user_id: str, job_name: str, doc: "CronDocument") -> bool:
    if document_hides_jobs(doc):
        block = _cut_job_from_block(doc.block or "", job_name)
        if block is None:
            if _document_names_job(doc, job_name):
                logger.warning(
                    "cron_md_write_refused user=%s reason=entry_not_separable job=%s",
                    user_id, job_name,
                )
            return False
        if not _write_cron_md(config, user_id, [], doc, block=block):
            return False
        logger.info("Removed job '%s' from CRON.md for user %s", job_name, user_id)
        return True

    jobs = doc.jobs
    original_count = len(jobs)
    jobs = [j for j in jobs if j.name != job_name]
    if len(jobs) == original_count:
        return False  # Job not found

    if not _write_cron_md(config, user_id, jobs, doc):
        return False
    logger.info("Removed job '%s' from CRON.md for user %s", job_name, user_id)
    return True


def set_job_enabled(config, conn, job, enabled: bool, *, by: str) -> str:
    """Switch one job on or off: the verb behind `!cron enable|disable` and the admin pane.

    CRON.md first and the row second, since the sync reads the file back on
    every tick. Returns ``"module"`` for a `_module.*` row, which is in nobody's
    CRON.md and whose table row is the only authority (ISSUE-392); ``"file"``
    when CRON.md now says so; ``"db_only"`` when it does not (no file, no such
    job in it, an entry that did not load, or a refused write), where the next
    sync reverts the row.
    """
    from istota.notifications.resolvers import cron_job as cron_job_source  # noqa: PLC0415

    if job.name.startswith(_MODULE_JOB_PREFIX):
        outcome = "module"
    elif update_job_enabled_in_cron_md(config, job.user_id, job.name, enabled, conn=conn):
        outcome = "file"
    else:
        outcome = "db_only"
    if enabled:
        db.enable_scheduled_job(conn, job.id)
    else:
        db.disable_scheduled_job(conn, job.id)
    # Closed on disable too: the inbox row an earlier suspension raised would
    # otherwise keep asking the user to re-enable a job switched off on purpose.
    cron_job_source.resolve_for_job(conn, job.user_id, job.id, by=by)
    return outcome


def remove_job_definition(config, user_id: str, job_name: str) -> bool:
    """Take a job out of CRON.md so the sync will not re-create its row.

    True when the file no longer names the job: it was removed, or it was never
    there (no workspace, no file, a row the file does not carry). False when the
    file still names it or exists and cannot be read, which is when deleting the
    row would be undone by the next sync. Must not be called inside a write
    transaction: the write lands on the mount (ISSUE-387).
    """
    if not config.has_workspace or remove_job_from_cron_md(config, user_id, job_name):
        return True
    doc = load_cron_document(config, user_id)
    if doc is not None:
        return not _document_names_job(doc, job_name)
    from .storage import user_config_file_lexists  # noqa: PLC0415 - import cycle

    # Only a file known to be absent answers True; a directory that cannot be
    # opened without following a link may still hold it.
    return user_config_file_lexists(config, user_id, "CRON.md") is False


# ---------------------------------------------------------------------------
# The page's writer: one whole job definition
#
# `validate_job_input` turns a form's fields into a `CronJob`, and
# `save_job_definition` splices it in under the file's lock. Refusal text goes
# back to the browser, so it names no value from the body, and the checks shared
# with the parser are handed `_FORM_JOB` rather than the job's name, since they
# log what they are given and a job name is model-writable.
# ---------------------------------------------------------------------------

_FORM_JOB = "(page)"
_MAX_JOB_NAME_CHARS = 100
_MAX_JOB_PROMPT_BYTES = 48 * 1024
_FORM_REACHES = ("limited", "public", "full")
_ROUTE_REFUSED = (
    "A job cannot deliver there. Choose an output this deployment has, or one of "
    "your own rooms that nobody else reads."
)


class JobFieldError(ValueError):
    """One field of a job the page sent cannot be saved. The text is for the person."""

    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(message)
        self.field = field_name
        self.message = message


@dataclass(frozen=True)
class JobSaveOutcome:
    status: str  # ok | locked | unreadable | changed | name_taken | not_found | too_large | invalid | failed
    errors: tuple[str, ...] = ()


def job_revision(job: CronJob) -> str:
    """What the page read, for the writer to compare. The job as the file renders it,
    plus the text a `prompt_file` holds, which the rendering only names: the form shows
    that text, so an edit of the file behind the page is a change too."""
    digest = hashlib.sha256(render_jobs_block([job]).encode("utf-8", "surrogatepass"))
    if job.prompt_file:
        digest.update(job.prompt.encode("utf-8", "surrogatepass"))
    return digest.hexdigest()


def job_text_digest(job: CronJob, *, is_admin: bool) -> str:
    """The digest the next sync will compute for this job, by the sync's own steps."""
    return egress.job_digest(_values_the_sync_writes(job, is_admin=is_admin))


def _values_the_sync_writes(job: CronJob, *, is_admin: bool) -> dict[str, object]:
    cmd_val, skill_val, skill_args_val = _resolve_job_dispatch(job)
    return _file_owned_values(
        job, cmd_val, skill_val, skill_args_val,
        fj_brain_or_none(job, is_admin), fj_provider_or_none(job, is_admin),
    )


def pending_decisions(
    conn, user_id: str, job: CronJob, *, ceiling: str, is_admin: bool, broker: bool = True,
) -> dict:
    """What this job, as the file states it now, waits on its owner for (#1336).

    Read from the file rather than the row, so the answer holds the moment a task has
    written CRON.md, before the next sync. It asks what `_sync_job_approvals` would
    ask: a `reach` past `ceiling` with no approval of this text, the declared hosts and
    skills while the job runs limited by default, and `mail` while it runs limited.
    A request the owner dismissed is `declined`. What the job was refused while running
    is only counted, since a page may have chosen those names.
    """
    subject = egress.cron_subject(job.name)
    grants = egress.grants_for(conn, user_id, subject)
    values = _values_the_sync_writes(job, is_admin=is_admin)
    digest = egress.job_digest(values)
    asks_credentials = broker and egress.credential_bar({**values, "name": job.name}) is None
    by_default = egress.unapproved_reach(job.reach, ceiling)
    approved = None
    if job.reach == egress.POSTURE_PUBLIC and f"public:{digest}" in grants:
        approved = egress.POSTURE_PUBLIC
    elif f"open:{digest}" in grants and egress.reach_permits(job.reach, "open"):
        approved = egress.REACH_FULL
    runs_as = approved or by_default
    asks: list[tuple[str, str]] = []
    request = egress.REACH_REQUESTS.get(job.reach)
    if request and runs_as != job.reach:
        asks.append((request, f"reach:{job.reach}"))
    asks.extend(
        (entry, entry) for entry in job.egress
        if not egress.entry_granted(grants, entry, digest)
        and (
            asks_credentials if egress.requested_credential(entry)
            else by_default == egress.REACH_LIMITED
        )
    )
    if (
        job.send_mail == egress.SEND_MAIL_POLICY
        and runs_as == egress.REACH_LIMITED
        and f"{egress.MAIL_REQUEST}:{digest}" not in grants
    ):
        asks.append((egress.MAIL_REQUEST, egress.MAIL_REQUEST))
    refused = egress.list_refused(conn, user_id, subject)
    dismissed = {item["entry"] for item in refused if item["dismissed"]}
    row = egress.job_row_by_subject(conn, user_id, subject)
    return {
        "name": job.name,
        "in_table": row is not None,
        "runs_as": runs_as,
        "approved": approved is not None,
        "waiting": [label for entry, label in asks if entry not in dismissed],
        "declined": [label for entry, label in asks if entry in dismissed],
        "refused_while_running": sum(
            1 for item in refused
            if not item["dismissed"]
            and egress.request_origin(item["entry"], item["origin"], row) == egress.ORIGIN_RUNTIME
        ),
    }


def _form_text(payload: dict, key: str, default: str) -> str:
    """A text field, stripped as the parser strips it, so the digest taken now is the
    one the sync computes. Absent keeps ``default``, and null is a clear."""
    if key not in payload:
        return default
    value = payload[key]
    if value is None:
        return ""
    if not isinstance(value, str):
        raise JobFieldError(key, "This must be text.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise JobFieldError(key, "This holds characters that cannot be stored.") from None
    return value.strip()


def _form_bool(payload: dict, key: str, default: bool) -> bool:
    if key not in payload:
        return default
    value = payload[key]
    if not isinstance(value, bool):
        raise JobFieldError(key, "This must be true or false.")
    return value


def _check_job_name(name: str) -> None:
    if not name:
        raise JobFieldError("name", "A job needs a name.")
    if len(name) > _MAX_JOB_NAME_CHARS:
        raise JobFieldError("name", f"A job name is at most {_MAX_JOB_NAME_CHARS} characters.")
    if any(unicodedata.category(ch) == "Cc" for ch in name):
        raise JobFieldError("name", "A job name cannot hold control characters.")
    if name.startswith(_MODULE_JOB_PREFIX):
        raise JobFieldError("name", f"Names starting with {_MODULE_JOB_PREFIX} are reserved.")


def _apply_job_text(job: CronJob, payload: dict, stored: CronJob | None, is_admin: bool) -> None:
    """The prompt or command. Unchanged text on a `prompt_file` job keeps the reference;
    changed text clears it, the writer externalizes as usual, and the old file stays."""
    kind_default = "" if stored is None else ("command" if stored.command else "prompt")
    kind = _form_text(payload, "kind", kind_default)
    if kind == "prompt":
        # The newlines `read_owner_text` hands back from an externalized prompt, or the
        # digest taken now would not be the one the sync computes.
        prompt = _form_text(payload, "prompt", job.prompt).replace("\r\n", "\n").replace("\r", "\n")
        if not prompt:
            raise JobFieldError("prompt", "A prompt job needs a prompt.")
        if stored is None or prompt != stored.prompt:
            if len(prompt.encode("utf-8")) > _MAX_JOB_PROMPT_BYTES:
                raise JobFieldError("prompt", "A prompt is at most 48 KiB.")
            job.prompt_file = ""
        job.prompt = prompt
        job.command = ""
    elif kind == "command":
        command = _form_text(payload, "command", job.command)
        if not command:
            raise JobFieldError("command", "A command job needs a command.")
        job.command = command
        job.prompt = ""
        job.prompt_file = ""
        if fj_is_disallowed_command(job, is_admin):
            raise JobFieldError(
                "command",
                "Command jobs are admin-only. Use a prompt, or a plain "
                "`istota-skill <skill> ...` command.",
            )
    else:
        raise JobFieldError("kind", "A job is a prompt or a command.")


def _check_job_target(config, user_id: str, target: str) -> None:
    """A target the page may save. A `room:<token>` leaf delivers into that room as a
    `web:<token>` leaf does, so it takes the same room check, which the surface list and
    the descriptor check do not otherwise apply to it."""
    from .transport import parse_output_target
    from .transport.route_checks import validate_descriptor_rooms, validate_descriptor_surfaces

    leaves = []
    for leaf in parse_output_target(target):
        if leaf.surface == "room":
            if not leaf.channel:
                raise JobFieldError("target", "A room target names its room.")
            leaves.append(f"web:{leaf.channel}")
        else:
            leaves.append(f"{leaf.surface}:{leaf.channel}" if leaf.channel else leaf.surface)
    descriptor = ",".join(leaves)
    try:
        validate_descriptor_surfaces(config, descriptor)
        validate_descriptor_rooms(config, descriptor, user_id)
    except ValueError:
        raise JobFieldError("target", _ROUTE_REFUSED) from None


def _job_room(
    config, user_id: str, payload: dict, job: CronJob, stored: CronJob | None,
) -> str:
    """The `room` a job stores for its target. The server sets it for a `room:` or `web:`
    leaf, so the answer lands as a turn (ISSUE-511). A Talk target takes the token sent.
    A pairing the file already has on an unchanged target, such as `sms` with its private
    room, is left as it stands, and anything else names no room. So is a room target with
    no `room` on a job that asks for a credential: to the sync that job has no room, and
    writing one would end what its owner approved."""
    from .transport import parse_output_target
    from .transport.route_checks import validate_talk_route_token

    sent = _form_text(payload, "room", job.room)
    keeps_no_room = (
        stored is not None and job.target == stored.target and not stored.room
        and any(egress.requested_credential(entry) for entry in stored.egress)
    )
    leaves = parse_output_target(job.target)
    for leaf in leaves:
        if leaf.surface in ("room", "web") and leaf.channel:
            return "" if keeps_no_room else leaf.channel
    if any(leaf.surface == "talk" for leaf in leaves):
        if stored is None or sent != stored.room:
            try:
                validate_talk_route_token(config, sent, user_id)
            except ValueError:
                raise JobFieldError("room", _ROUTE_REFUSED) from None
        return sent
    if stored is not None and job.target == stored.target and sent == stored.room:
        return sent
    return ""


def _is_new_value(value: str, stored: CronJob | None, name: str) -> bool:
    """Whether a restricted field needs judging. A value unchanged from the file is
    never judged again, so a job whose owner lost a right can still be edited, and
    clearing one is always allowed."""
    return bool(value) and value != (getattr(stored, name) if stored is not None else "")


def _apply_brain_and_provider(
    config, user_id: str, payload: dict, job: CronJob, stored: CronJob | None,
) -> None:
    from .brain import native_providers, resolve_brain_kind, room_selectable_kinds
    from .brain._resolve import native_reach_ids

    is_admin = config.is_admin(user_id)
    brain = _form_text(payload, "brain", job.brain)
    if _is_new_value(brain, stored, "brain"):
        if not is_admin:
            raise JobFieldError("brain", "Only an admin can pin a job to a brain.")
        if brain not in room_selectable_kinds(config.brain):
            raise JobFieldError("brain", "This deployment does not offer that brain.")
    job.brain = brain

    provider = _form_text(payload, "provider", job.provider)
    if _is_new_value(provider, stored, "provider"):
        if not is_admin:
            raise JobFieldError("provider", "Only an admin can choose a job's provider.")
        kind = resolve_brain_kind("scheduled", config.brain, override=brain or None).kind
        if kind != "native":
            raise JobFieldError("provider", "Only a job on the native brain has a provider.")
        if provider not in native_reach_ids(config) or provider not in native_providers(config.brain):
            raise JobFieldError("provider", "The native brain may not send to that provider.")
    job.provider = provider


def _apply_model_and_effort(
    config, user_id: str, payload: dict, job: CronJob, stored: CronJob | None,
) -> None:
    """After the brain and provider, which the model is judged against. A model unchanged
    from the file stays, even one its owner may no longer pick: the sync drops it, as it
    does today. Whitespace is refused here because `_validate_model` lets it through for
    the file's sake, before it asks who may pick what."""
    is_admin = config.is_admin(user_id)
    model = _form_text(payload, "model", job.model)
    if model != (stored.model if stored is not None else ""):
        if any(ch.isspace() for ch in model):
            raise JobFieldError("model", "A model name has no spaces.")
        if model and not _validate_model(
            _FORM_JOB, user_id, model, config,
            job.brain if is_admin else "", [],
            provider=job.provider if is_admin else "",
        ):
            raise JobFieldError("model", "You cannot pick that model for this job.")
        job.model_refused = False
        job.model_split = None
    job.model = model

    effort = _form_text(payload, "effort", job.effort)
    if _is_new_value(effort, stored, "effort") and effort not in _KNOWN_EFFORT_VALUES:
        raise JobFieldError("effort", "That is not an effort level.")
    job.effort = effort


def _apply_publish(
    config, user_id: str, payload: dict, job: CronJob, stored: CronJob | None,
) -> None:
    from istota.briefings.sources.kv import parse_shared_kv_target
    from istota.sandbox.kv_namespaces import is_reserved_namespace

    target = _form_text(payload, "publish_shared_kv", job.publish_shared_kv)
    if _is_new_value(target, stored, "publish_shared_kv"):
        if not config.is_shared_kv_writer(user_id):
            raise JobFieldError("publish_shared_kv", "You cannot publish to shared content.")
        namespace, key = parse_shared_kv_target(target)
        if not namespace or not key:
            raise JobFieldError("publish_shared_kv", "A publish target is <namespace>/<key>, or a key.")
        if is_reserved_namespace(namespace):
            raise JobFieldError("publish_shared_kv", "That namespace is reserved.")
    job.publish_shared_kv = target

    trusted = _form_bool(payload, "publish_shared_kv_trusted", job.publish_shared_kv_trusted)
    if trusted and not (stored is not None and stored.publish_shared_kv_trusted):
        if not config.is_shared_kv_writer(user_id):
            raise JobFieldError("publish_shared_kv_trusted", "You cannot publish to shared content.")
        if not target:
            raise JobFieldError("publish_shared_kv_trusted", "Trust needs a publish target.")
    job.publish_shared_kv_trusted = trusted and bool(target)


def _apply_egress(
    config, user_id: str, payload: dict, job: CronJob, stored: CronJob | None,
) -> None:
    """The requests a job makes. `_validate_egress`'s own skill sentence names the entry,
    so that refusal is worded here. After `_job_room`, since a job with a room asks for no
    credential, and `_candidate_errors` leaves an unchanged room out. `egress_kept` is not
    the form's to change: an entry in it stays and is not judged, sent or not."""
    if "egress" not in payload:
        return
    raw = payload["egress"]
    if not isinstance(raw, list):
        raise JobFieldError("egress", "This must be a list of hosts and skill:<name> entries.")
    held = set(stored.egress_kept) if stored is not None else set()
    judged = [entry for entry in raw if not (isinstance(entry, str) and entry.strip() in held)]
    errors: list[str] = []
    declared, refused = _validate_egress(
        _FORM_JOB, config, user_id, judged, errors, room=job.room,
    )
    if any(egress.requested_credential(entry) for entry in refused):
        sentence = _ROOM_ASKS_NO_CREDENTIAL
        raise JobFieldError("egress", f"{sentence[0].upper()}{sentence[1:]}.")
    if any(entry.startswith("skill:") for entry in refused):
        raise JobFieldError("egress", "That is not a skill that needs approval and that you can use.")
    if errors:
        raise JobFieldError("egress", errors[0].removeprefix(f"Job '{_FORM_JOB}': "))
    if stored is None or declared != stored.egress:
        job.egress_written = None
    job.egress = declared


def validate_job_input(config, user_id: str, payload, stored: CronJob | None) -> CronJob:
    """The candidate job from the page's fields, or `JobFieldError`.

    Starts from ``stored`` where there is one, so what the form does not send is kept.
    Run before the file's lock is taken: `save_job_definition` compares ``stored``'s
    revision under the lock, so a job edited since is refused there.
    """
    if not isinstance(payload, dict):
        raise JobFieldError("body", "This is not a job.")
    is_admin = config.is_admin(user_id)
    job = dataclasses.replace(stored) if stored is not None else CronJob(name="", cron="")

    name = _form_text(payload, "name", job.name)
    if stored is None or name != stored.name:
        _check_job_name(name)
    job.name = name

    job.cron = _form_text(payload, "cron", job.cron)
    if not job.cron or not croniter.is_valid(job.cron):
        raise JobFieldError("cron", "That is not a cron schedule.")

    job.timezone = _form_text(payload, "timezone", job.timezone)
    if job.timezone not in ("", USER_CLOCK) and not is_valid_timezone(job.timezone):
        raise JobFieldError("timezone", "That is not a timezone Istota knows.")

    _apply_job_text(job, payload, stored, is_admin)

    job.target = _form_text(payload, "target", job.target)
    if job.target and (stored is None or job.target != stored.target):
        _check_job_target(config, user_id, job.target)
    job.room = _job_room(config, user_id, payload, job, stored)

    job.enabled = _form_bool(payload, "enabled", job.enabled)
    job.once = _form_bool(payload, "once", job.once)
    job.silent_unless_action = _form_bool(payload, "silent_unless_action", job.silent_unless_action)
    job.skip_log_channel = _form_bool(payload, "skip_log_channel", job.skip_log_channel)

    # On edit the Access control sets it, through `update_job_reach_in_cron_md`.
    if stored is None:
        reach = _form_text(payload, "reach", "")
        if reach and reach not in _FORM_REACHES:
            raise JobFieldError("reach", "Access is limited, public or full.")
        job.reach = reach

    _apply_brain_and_provider(config, user_id, payload, job, stored)
    _apply_model_and_effort(config, user_id, payload, job, stored)
    _apply_publish(config, user_id, payload, job, stored)
    _apply_egress(config, user_id, payload, job, stored)

    job.send_mail = _form_text(payload, "send_mail", job.send_mail) or egress.SEND_MAIL_HELD
    if job.send_mail not in egress.SEND_MAIL_VALUES:
        raise JobFieldError("send_mail", "Mail a job sends is held, or follows your setting.")

    job.mail_posture = _form_text(payload, "mail_posture", job.mail_posture)
    if job.mail_posture not in MAIL_POSTURE_VALUES:
        raise JobFieldError(
            "mail_posture", "How a job answers mail is as a correspondent, or with your context.",
        )
    if job.mail_posture == CORRESPONDENT and not job.precheck:
        raise JobFieldError("mail_posture", "Only a job with a precheck answers mail as a correspondent.")
    return job


def _candidate_errors(config, user_id: str, job: CronJob, stored: CronJob | None) -> list[str]:
    """What the sync's own parser says of this job alone. Four things the file may hold
    and the parser reports are left out when unchanged from ``stored``: a model its owner
    may no longer pick, a kept or unreadable `egress` entry, a mistyped `reach`, which the
    Access control sets, and a room they have since left, all of which a save keeps as they are.
    The sync and dispatch still refuse that room."""
    probe = dataclasses.replace(job)
    if stored is not None:
        if job.model == stored.model:
            probe.model = ""
        if (job.room, job.target) == (stored.room, stored.target):
            probe.room = ""
            probe.target = ""
        probe.egress_kept = tuple(e for e in job.egress_kept if e not in stored.egress_kept)
        if job.reach_written == stored.reach_written:
            probe.reach_written = ""
        if job.egress_written == stored.egress_written:
            probe.egress_written = None
    content = f"```toml\n{render_jobs_block([probe])}```\n"
    return cron_document_errors(content, config, user_id)


def save_job_definition(
    config, user_id: str, job: CronJob, *,
    original_name: str | None, expected_revision: str | None,
) -> JobSaveOutcome:
    """Add a job (``original_name`` None) or replace one, under the file's lock.

    Must not be called inside a write transaction: the write lands on the mount
    (ISSUE-387). The row moves on the daemon's next sync, not here, since a scheduler
    tick holding the older text could otherwise run after this and write it back.
    """
    if not config.has_workspace:
        return JobSaveOutcome("unreadable")
    outcome: JobSaveOutcome | None = None

    def locked() -> bool:
        nonlocal outcome
        # A copy: the writer stamps `prompt_file` on what it externalizes, even when
        # the write then fails.
        outcome = _save_job_locked(
            config, user_id, dataclasses.replace(job), original_name, expected_revision,
        )
        return outcome.status == "ok"

    _with_cron_md_lock(config, user_id, locked)
    return outcome if outcome is not None else JobSaveOutcome("locked")


def job_file_writable(config, user_id: str, doc: "CronDocument | None") -> bool:
    """Whether a whole job may be written over ``doc``, this user's CRON.md as just read.
    No document is fine only where there is no file."""
    from .storage import user_config_file_lexists  # noqa: PLC0415 - import cycle

    if doc is None:
        return user_config_file_lexists(config, user_id, "CRON.md") is False
    return not (document_hides_jobs(doc) or doc.block is None)


def _save_job_locked(
    config, user_id: str, job: CronJob,
    original_name: str | None, expected_revision: str | None,
) -> JobSaveOutcome:
    doc = load_cron_document(config, user_id)
    if not job_file_writable(config, user_id, doc):
        return JobSaveOutcome("unreadable")
    jobs = list(doc.jobs) if doc is not None else []

    position = None
    stored = None
    if original_name is not None:
        for index, candidate in enumerate(jobs):
            if candidate.name == original_name:
                position, stored = index, candidate
                break
        if stored is None:
            return JobSaveOutcome("not_found")
        if job_revision(stored) != expected_revision:
            return JobSaveOutcome("changed")
    if job.name != original_name and any(other.name == job.name for other in jobs):
        return JobSaveOutcome("name_taken")

    errors = _candidate_errors(config, user_id, job, stored)
    if errors:
        return JobSaveOutcome("invalid", tuple(errors))

    if position is None:
        jobs.append(job)
    else:
        jobs[position] = job
    if len(_cron_md_content(jobs, doc).encode("utf-8")) > USER_CONFIG_READ_CAP_BYTES:
        return JobSaveOutcome("too_large")
    if not _write_cron_md(config, user_id, jobs, doc):
        return JobSaveOutcome("failed")
    return JobSaveOutcome("ok")
