"""!command dispatch system — synchronous commands intercepted before task queue."""

import dataclasses
import functools
import json
import logging
import os
import re
import signal
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path


from typing import TYPE_CHECKING, Literal, get_args

from istota import db
from istota.rooms import policy as room_policy
from .brain import (
    Brain,
    EFFORT_LEVELS,
    KNOWN_BRAIN_KINDS,
    effective_fallback_kind,
    make_brain,
    model_namespace_for_kind,
    resolve_brain_kind,
    room_selectable_kinds,
)
from .brain._aliases import split_effort
from .lib.date_parse import stored_utc_bound
from .memory import search as memory_search_mod
from istota.sandbox.process_group import signal_task_worker
from .config import Config
from .confirmations import closed_answers
# The static room-model table: a stdlib-only leaf importing nothing, so it
# costs this module — which is imported on the Talk polling path — nothing.
from istota.rooms.surfaces import is_room_member, is_weak_surface
from istota.transport.registry import PERSON_SOURCE_TYPES
# The cost-render rule, imported rather than copied. It already has two
# implementations — this one and `web/src/lib/usageFormat.ts` — pinned against
# each other by a parity test; a third, inside a surface, is exactly what those
# tests exist to prevent. `usage_render` is a stdlib-only leaf, so it costs this
# module (imported on the Talk polling path) nothing to take at import time.
from istota.usage.render import COST_PLACEHOLDER, fmt_int, render_cost

if TYPE_CHECKING:
    from istota.usage.subscription import Spend, UsageSnapshot, UsageWindow
    from .transport.registry import TransportRegistry

logger = logging.getLogger("istota.commands")


@dataclass
class CommandContext:
    """Everything a ``!command`` handler needs, free of any one surface.

    A handler reads ``config`` / ``conn`` / ``user_id`` / ``conversation_token``
    / ``args`` like before. ``surface`` (``"talk"`` | ``"web"`` | future
    ``"matrix"``) and ``registry`` let the handful of commands that genuinely
    need surface-specific behavior (room-name resolution, the Talk-only search
    enhancement) branch on the surface or resolve a transport — instead of being
    handed a baked-in ``TalkClient``. Most handlers ignore both.
    """

    config: Config
    conn: sqlite3.Connection
    user_id: str
    conversation_token: str
    args: str
    surface: str = "talk"
    registry: "TransportRegistry | None" = None
    # The name the user actually typed, before alias resolution. Almost every
    # handler ignores it; `!confirm` reads it because `!yes` and `!no` are two
    # answers to one question and the alias table maps both onto one handler.
    invoked_as: str = ""
    # The surface's own reading of its roster, for a room the registry may not
    # yet know is shared (a Talk group whose roster has not been recorded).
    is_group_chat: bool = False
    # Output slot: a handler that returns plain text but also has a structured
    # payload (e.g. !search's result cards) sets this; ``dispatch`` threads it
    # onto the returned ``CommandResult.data`` for rich stream surfaces. Most
    # handlers leave it None and just return their text.
    result_data: dict | None = None

    @property
    def weak(self) -> bool:
        """Whether this command came from a weak surface (#1127), read from the
        surface table, so a handler called without ``dispatch`` still sees it."""
        return is_weak_surface(self.surface)


@dataclass
class CommandResult:
    """Outcome of ``dispatch``.

    ``handled`` is False only when the content was not a ``!command`` at all (the
    caller falls through to task creation). ``text`` is the command's response.
    ``delivered`` is True when ``dispatch`` already pushed ``text`` to the
    surface (push surfaces like Talk); on stream surfaces (web chat) it stays
    False and the caller renders ``text`` inline.
    """

    handled: bool
    text: str | None = None
    delivered: bool = False
    # Optional structured payload for rich stream surfaces (web chat). Push
    # surfaces (Talk) ignore it and render `text`; the web caller forwards it as
    # `command_data` so the client can render a dedicated component. Additive and
    # backward-compatible — absent `data` behaves exactly as before.
    data: dict | None = None


# Type for command handlers — a single surface-agnostic context in. A handler
# returns plain `text`, or a `CommandResult` when it also carries a structured
# `data` payload (e.g. !search's clickable result cards).
CommandHandler = Callable[[CommandContext], Awaitable["str | CommandResult"]]

# Command registry: name -> (handler, help_text)
COMMANDS: dict[str, tuple[CommandHandler, str]] = {}

# Hidden command aliases: alias -> canonical command name. Resolved in
# `dispatch` but omitted from `!help` / autocomplete (which read `COMMANDS`).
# Read by name outside this module: `GET /chat/commands` serializes it as
# `command_aliases` so the web client can tell that `!inject` is a command
# without it reaching the popover (ISSUE-350). Renaming this needs that
# endpoint and `tests/test_web_chat_commands.py` changed with it.
_COMMAND_ALIASES: dict[str, str] = {
    "inject": "steer",
    # Answering a held task. `!confirm` is the documented spelling; these are
    # the words people actually type, and `!no` needs to reach the same handler
    # as `!yes` so a decline is not a different command to learn. `cmd_confirm`
    # reads `ctx.invoked_as` to tell them apart.
    "yes": "confirm",
    "y": "confirm",
    "approve": "confirm",
    "no": "confirm",
    "n": "confirm",
    "decline": "confirm",
    "reject": "confirm",
    # For the reader who wants only the plan windows and guesses a name for
    # them. It runs the same handler and does not filter the output — the token
    # totals directly above the windows are half of the answer to "how much
    # headroom is left", and splitting them would mean always typing both.
    "limits": "usage",
}

# Brain kinds that can be steered mid-flight (`!steer`). A brain may *declare*
# `supports_steering` before its live wiring lands, so the command layer gates
# on this explicit set.
_STEERABLE_KINDS: frozenset[str] = frozenset({"native", "claude_code"})


# What a command does on a weak surface (#1127): ``allowed`` runs as anywhere,
# ``refused`` is refused by `dispatch` before the handler, ``checked`` decides
# per verb inside the handler through `_weak_refusal`. A weak surface may read
# what its own turn could reach and may stop things; it may not start, release
# or widen anything, nor read across the user's other rooms.
WeakPolicy = Literal["allowed", "refused", "checked"]
_WEAK_POLICIES = frozenset(get_args(WeakPolicy))

# Name -> declaration, beside `COMMANDS` rather than in its tuples, which the web
# command list and `!help` unpack. `dispatch` reads a missing entry as refused.
COMMAND_WEAK: dict[str, WeakPolicy] = {}


def command(name: str, help_text: str, *, weak: WeakPolicy):
    """Decorator to register a command handler.

    ``weak`` has no default, so a new command cannot register without saying
    what it does on a weak surface.
    """
    if weak not in _WEAK_POLICIES:
        raise ValueError(f"!{name}: weak must be one of {sorted(_WEAK_POLICIES)}, not {weak!r}")

    def decorator(func: CommandHandler):
        COMMANDS[name] = (func, help_text)
        COMMAND_WEAK[name] = weak
        return func

    return decorator


def _weak_refusal(ctx: "CommandContext", what: str) -> str | None:
    """The refusal for ``what`` asked from a weak surface, else None."""
    if not ctx.weak:
        return None
    return f"{what} can't be done by SMS. Use the web, Talk or WhatsApp."


def parse_command(content: str) -> tuple[str, str] | None:
    """Parse a !command message. Returns (command_name, args_str) or None."""
    content = content.strip()
    if not content.startswith("!"):
        return None
    match = re.match(r"^!(\w+)\s*(.*)", content, re.DOTALL)
    if not match:
        return None
    return (match.group(1).lower(), match.group(2).strip())


def canonical_command_name(content: str) -> str | None:
    """The command ``content`` names, hidden aliases resolved (`!no` is
    ``confirm``), or None when it is not a ``!command``. Known or not."""
    parsed = parse_command(content)
    if parsed is None:
        return None
    return _COMMAND_ALIASES.get(parsed[0], parsed[0])


# `!model <alias> <prompt>` — one-shot model override for a single task.
# The alias table is owned by the active brain (each brain implementation
# carries its own provider-specific model namespace); this surface is just
# the user-facing parser plus a usage helper. Roles like ``smart`` are
# resolved by the brain through the global operator-override table in
# ``brain._roles``.


# The `!model <alias> <prompt>` grammar, in one place. `is_model_prefix` is the
# half a caller can ask *before* building a brain, which matters on the Talk
# poll's per-message path: the brain is now the room's own, so constructing one
# per message would build (and never close) a provider client for every message
# in a native-pinned room, not only for the `!model` ones.
_MODEL_PREFIX_RE = re.compile(r"^!model\b\s*(\S+)?\s*(.*)", re.DOTALL | re.IGNORECASE)


def is_model_prefix(content: str) -> bool:
    """Whether ``content`` is a ``!model`` prefix at all, without needing a brain.

    Exactly the test ``parse_model_prefix`` makes before it touches the brain,
    so the two cannot disagree about what counts as a prefix.
    """
    return bool(_MODEL_PREFIX_RE.match((content or "").strip()))


@dataclass
class ModelPrefix:
    """Result of parsing a `!model` prefix.

    `unknown_alias` is set when the prefix matched but the alias didn't resolve
    (or no alias was supplied) — caller posts a usage message. An optional
    ``:effort`` modifier (`opus:high`, `smart:low`) is handled by the brain's
    ``resolve_alias``. Otherwise `model`/`effort` carry the override (both may be
    None for the explicit "default" alias) and `remainder` is the prompt with
    the prefix stripped.
    """

    model: str | None
    effort: str | None
    remainder: str
    unknown_alias: str | None = None
    # Why the selection was refused, for a person: set beside `unknown_alias`
    # when the resolver gave a reason (not enabled, ambiguous, not runnable).
    refusal: str | None = None
    # The provider `model` is an id of (model-catalogue D22): "" for the
    # brain's default, None to take the room's standing provider.
    provider: str | None = None


def parse_model_prefix(
    content: str, brain: Brain, *, config: Config | None = None, user_id: str | None = None,
    room_provider: str | None = None,
) -> ModelPrefix | None:
    """Parse a `!model <selection> <prompt>` prefix.

    Returns None when `content` is not a `!model` prefix at all (so the
    caller's normal command-dispatch path runs unchanged). With ``config``,
    the selection is a person's (`brain._resolve.resolve_for_person`): an
    admin picks from the whole catalogue, anyone else from `[models]
    enabled`, aliases are open to both, and a pattern is accepted. The model
    returned is what the task stores, an alias name or a ref, which
    `record_inbound` resolves at task creation. ``room_provider`` is the
    room's stored provider: the selection is resolved within it, and an
    admin's ``provider/id`` of another listed provider names that provider
    for this one task. Without ``config`` the brain's own alias table answers,
    as before.
    """
    stripped = content.strip()
    match = _MODEL_PREFIX_RE.match(stripped)
    if not match:
        return None
    raw = (match.group(1) or "").strip()
    alias = raw.lower()
    remainder = match.group(2).strip()
    if not alias:
        return ModelPrefix(model=None, effort=None, remainder=remainder, unknown_alias=alias)
    if config is not None:
        return _person_model_prefix(raw, remainder, brain, config, user_id, room_provider)
    resolved = brain.resolve_alias(alias)
    if resolved is None:
        return ModelPrefix(model=None, effort=None, remainder=remainder, unknown_alias=alias)
    model, effort = resolved
    return ModelPrefix(model=model, effort=effort, remainder=remainder)


def _person_model_prefix(
    raw: str, remainder: str, brain: Brain, config: Config, user_id: str | None,
    room_provider: str | None = None,
) -> ModelPrefix:
    from .brain._resolve import (
        DEFAULT_ALIAS,
        ResolveError,
        describe_resolve_error,
        select_for_person,
    )

    base, suffix_effort = split_effort(raw)
    if base.lower() == DEFAULT_ALIAS:
        # `!model default`: the brain's own model, escaping the room's pin.
        return ModelPrefix(model=None, effort=suffix_effort, remainder=remainder)
    picked = select_for_person(
        raw, config,
        kind=getattr(brain, "kind", None),
        provider=room_provider,
        is_admin=bool(user_id) and config.is_admin(user_id),
        allow_patterns=True,
    )
    if isinstance(picked, ResolveError):
        return ModelPrefix(
            model=None, effort=None, remainder=remainder,
            unknown_alias=raw.lower(), refusal=describe_resolve_error(picked),
        )
    return ModelPrefix(
        model=picked.model,
        effort=picked.effort,
        remainder=remainder,
        provider=picked.provider or "",
    )


def model_prefix_usage(brain: Brain) -> str:
    """User-facing help string listing the active brain's `!model` aliases."""
    aliases = [alias for alias, _model, _effort in brain.list_aliases()]
    return f"Usage: `!model <alias> <prompt>`. Aliases: {', '.join(f'`{a}`' for a in aliases)}."


@dataclass
class ModelPrefixOutcome:
    """Surface-agnostic result of pre-processing a message for a `!model` prefix.

    ``matched`` is True when the message started with ``!model``. ``usage`` is
    set when the prefix was malformed (unknown alias, or no prompt and no
    attachments) — the caller shows it and stops. Otherwise ``model`` / ``effort``
    carry the override and ``content`` is the prompt with the prefix stripped.
    Both Talk inbound and the web send handler call this so the rule
    ("`!model opus` alone is valid only with an attachment") lives in one place.
    """

    matched: bool
    content: str
    model: str | None = None
    effort: str | None = None
    usage: str | None = None
    # See `ModelPrefix.provider`.
    provider: str | None = None


def resolve_model_prefix(
    content: str, brain: Brain, *, has_attachments: bool = False,
    config: Config | None = None, user_id: str | None = None,
    room_provider: str | None = None,
) -> ModelPrefixOutcome:
    """Apply the shared `!model <selection> <prompt>` rule across surfaces.

    Pass ``config`` and the sender's ``user_id`` so the selection is bounded
    by who is choosing, and the room's stored ``room_provider`` (see
    `parse_model_prefix`).
    """
    prefix = parse_model_prefix(
        content, brain, config=config, user_id=user_id, room_provider=room_provider,
    )
    if prefix is None:
        return ModelPrefixOutcome(matched=False, content=content)
    if prefix.unknown_alias is not None:
        usage = model_prefix_usage(brain)
        if prefix.refusal:
            usage = f"{prefix.refusal}\n{usage}"
        return ModelPrefixOutcome(matched=True, content=content, usage=usage)
    # "!model opus" with no prompt is only meaningful when there's an attachment
    # to act on; otherwise there's nothing to do — show usage.
    if not prefix.remainder.strip() and not has_attachments:
        return ModelPrefixOutcome(matched=True, content=content, usage=model_prefix_usage(brain))
    return ModelPrefixOutcome(
        matched=True, content=prefix.remainder, model=prefix.model, effort=prefix.effort,
        provider=prefix.provider,
    )


def room_provider(conn, room_token: str) -> str | None:
    """The room's stored provider (model-catalogue D22), or None. Never raises."""
    try:
        room = db.get_room(conn, room_token) if room_token else None
    except Exception:  # noqa: BLE001 — a room read must not raise into a poll loop
        logger.debug("room_provider: room read failed", exc_info=True)
        return None
    value = getattr(room, "provider", None) if room is not None else None
    return value if isinstance(value, str) and value else None


def brain_for_room(config: Config, conn, room_token: str, source_type: str):
    """The ``BrainConfig`` a new task in this room would run under.

    Reads ``rooms.brain`` for ``room_token`` — the *canonical* token, so a
    caller holding a surface-native ref resolves it first — and hands it to
    ``resolve_brain_kind`` as the override. The answer is the same one the
    executor will compute for the next task in this room, which is what makes it
    the right brain to resolve a model alias against: every writer of
    ``rooms.model`` and every surface that *offers* a model name goes through
    this, so a room can never be handed an id its own brain cannot resolve.

    Composition is ``make_brain(brain_for_room(...))`` at each call site — a
    consumer resolving an alias needs an instance, and this returns config.

    The per-user native API-key overlay the executor applies is deliberately
    **not** applied: this path resolves alias names and never reaches a
    provider, so a secrets lookup on the Talk poll's inner loop would buy
    nothing.

    Never raises. An unreadable room falls through to the source-type layer,
    which is the answer this returned before the column existed.

    ``resolve_brain_kind`` is **inside** the guard, not after it. `rooms.brain`
    is a `TEXT` column with no `CHECK`, SQLite is dynamically typed, and that
    function opens with `(override or "").strip()` — so a non-string value on
    the row raises `AttributeError` from a call that looks total. The one caller
    that most needs this never to raise is the Talk poll's per-message loop,
    which runs inside the batch transaction with nothing between it and the
    top: an exception there drops every remaining conversation's messages and
    rolls back the cursors, so the batch is re-read and re-aborts every cycle.
    `executor._native_web_fetch_enabled` guards the identical call for the same
    reason.
    """
    try:
        override = None
        if room_token:
            room = db.get_room(conn, room_token)
            if room is not None:
                override = getattr(room, "brain", None)
        return resolve_brain_kind(source_type, config.brain, override=override)
    except Exception:  # noqa: BLE001 — a room read must not raise into a poll loop
        logger.debug("brain_for_room: falling back to the source-type answer", exc_info=True)
        return resolve_brain_kind(source_type, config.brain)


def _model_namespace(brain_config) -> str | None:
    """The model namespace a resolved ``BrainConfig`` reads aliases in.

    ``None`` when the kind is not one that builds, which callers read as "not
    known" rather than as "the same namespace" — the safe direction for D5's
    clearing rule is to drop a pin whose portability could not be established.

    A **lookup** since ISSUE-417: `model_namespace` is a class attribute, and
    constructing a brain to read one is not free. The `try` stays because this is
    reached from the Talk poll loop, but `model_namespace_for_kind` does not
    raise; it is a belt for a caller passing something odd.
    """
    try:
        return model_namespace_for_kind(getattr(brain_config, "kind", None))
    except Exception:  # noqa: BLE001 — an unbuildable kind is an unknown namespace
        logger.debug("model namespace lookup failed", exc_info=True)
        return None


async def resolve_room_name(ctx: CommandContext, token: str) -> str:
    """Resolve a channel token to a human-readable name, surface-agnostically.

    Talk goes through the registered transport's ``resolve_channel_name`` (an OCS
    read); web chat reads the room's stored name, registry first — the per-user
    handle is a mint-time snapshot and can still hold the ``"Talk room"``
    placeholder long after the room has a real title (ISSUE-474). Any other
    surface falls back to the opaque token.
    """
    if not token:
        return token
    if ctx.registry is not None:
        transport = ctx.registry.get(ctx.surface)
        resolver = getattr(transport, "resolve_channel_name", None)
        if resolver is not None:
            try:
                return await resolver(token)
            except Exception:
                return token
    if ctx.surface == "web":
        try:
            name = db.room_display_name(
                db.get_room(ctx.conn, token),
                db.get_web_chat_room_by_token(ctx.conn, token),
            )
            if name:
                return name
        except Exception:
            pass
    return token


async def _deliver_result(
    config: Config,
    registry: "TransportRegistry | None",
    surface: str,
    conversation_token: str,
    text: str,
    data: dict | None = None,
) -> CommandResult:
    """Push ``text`` to the surface (push transports) or return it for the caller
    to render (stream surfaces / no registered transport).

    ``data`` (a structured payload) rides along on the returned result for
    stream surfaces to render; push transports deliver only ``text``."""
    transport = registry.get(surface) if registry is not None else None
    is_push = (
        transport is not None
        and getattr(transport.capabilities, "surface_class", "push") == "push"
    )
    if is_push and text:
        try:
            await transport.deliver(conversation_token, text)
        except Exception as e:
            logger.error("Command delivery to %s failed: %s", surface, e, exc_info=True)
        return CommandResult(handled=True, text=text, delivered=True, data=data)
    return CommandResult(handled=True, text=text, delivered=False, data=data)


async def dispatch(
    config: Config,
    user_id: str,
    conversation_token: str,
    content: str,
    *,
    surface: str = "talk",
    conn: sqlite3.Connection | None = None,
    registry: "TransportRegistry | None" = None,
    is_group_chat: bool = False,
) -> CommandResult:
    """Dispatch ``content`` as a ``!command``, surface-agnostically.

    On a push surface (Talk) the result is delivered through the transport and
    ``CommandResult.delivered`` is True; on a stream surface (web chat) it is
    returned in ``CommandResult.text`` for the caller to render inline. Returns
    ``CommandResult(handled=False)`` when ``content`` is not a command.

    ``conn`` is reused when supplied (Talk inbound runs inside its poll
    transaction); otherwise a connection is opened for the handler. ``registry``
    is built on demand when omitted (``make_registry`` does no I/O).
    """
    parsed = parse_command(content)
    if parsed is None:
        return CommandResult(handled=False)

    invoked_as, args_str = parsed
    # The typed name is kept — `!yes` and `!no` share one handler and it needs
    # to know which was said.
    cmd_name = canonical_command_name(content)
    if registry is None:
        from .transport import make_registry
        registry = make_registry(config)

    if cmd_name not in COMMANDS:
        text = f"Unknown command `!{cmd_name}`. Type `!help` for available commands."
        return await _deliver_result(config, registry, surface, conversation_token, text)

    if is_weak_surface(surface) and COMMAND_WEAK.get(cmd_name, "refused") == "refused":
        text = f"!{cmd_name} can't be used by SMS. Use the web, Talk or WhatsApp."
        return await _deliver_result(config, registry, surface, conversation_token, text)

    handler, _ = COMMANDS[cmd_name]

    async def _run(active_conn: sqlite3.Connection) -> tuple[str, dict | None]:
        ctx = CommandContext(
            config=config,
            conn=active_conn,
            user_id=user_id,
            conversation_token=conversation_token,
            args=args_str,
            surface=surface,
            registry=registry,
            invoked_as=invoked_as,
            is_group_chat=is_group_chat,
        )
        result = await handler(ctx)
        # A handler returns plain text (and may set ``ctx.result_data`` for a
        # structured payload), or a CommandResult carrying its own text + data.
        if isinstance(result, CommandResult):
            return (result.text or "", result.data if result.data is not None else ctx.result_data)
        return (result, ctx.result_data)

    data: dict | None = None
    try:
        if conn is not None:
            text, data = await _run(conn)
        else:
            with db.get_db(config.db_path) as own_conn:
                text, data = await _run(own_conn)
    except Exception as e:
        logger.error("Command !%s failed: %s", cmd_name, e, exc_info=True)
        text = f"Command `!{cmd_name}` failed: {e}"

    return await _deliver_result(config, registry, surface, conversation_token, text or "", data)


# =============================================================================
# Command implementations
# =============================================================================


@command("help", "List available commands", weak="allowed")
async def cmd_help(ctx: CommandContext):
    lines = ["**Available commands:**", ""]
    for name, (_, help_text) in sorted(COMMANDS.items()):
        # `dispatch`'s own rule, so the list offers nothing it would refuse.
        if ctx.weak and COMMAND_WEAK.get(name, "refused") == "refused":
            continue
        lines.append(f"- `!{name}` -- {help_text}")
    lines.append("")
    lines.append("**Per-task model override:**")
    lines.append("")
    # The room's own brain: `!help` offers model names, which D5 Rule 2 binds
    # exactly as it binds the writers. Advertising `opus` in a room whose brain
    # resolves no such alias is the same defect as writing it, one step earlier.
    aliases = [alias for alias, _m, _e in make_brain(_ctx_brain(ctx)).list_aliases()]
    lines.append(f"- `!model <alias> <prompt>` — one-shot. Aliases: {', '.join(f'`{a}`' for a in aliases)}.")
    return "\n".join(lines)


# SQLite stores an INTEGER in eight bytes and raises `OverflowError` out of the
# driver above that, so the length bound is what keeps a long run of digits from
# reaching the database at all. 18 digits is comfortably inside the limit and far
# past any real task id.
_MAX_TASK_ID_DIGITS = 18


def parse_task_id(text: str) -> int | None:
    """A task id typed by a user, or None if the text is not one.

    One parser for the five commands that take an id (`!stop`, `!confirm`,
    `!more`, `!retry`, `!drafts`), each of which grew its own and drifted:
    `!retry` still tested `isdigit`, which is True for '²' and which `int()`
    then refuses, so a typo came back as "Command `!retry` failed: invalid
    literal for int()" instead of the usage line. `isdecimal` is the guard that
    fixes it, and all five had the *second* half of the same bug regardless —
    `'9' * 30` is decimal, converts fine in Python, and raises `OverflowError`
    from sqlite3 on the way into the query, which reaches the room as the same
    kind of internal error string.

    Strips a single leading `#`, so `!stop #` is a malformed id rather than the
    empty string a repeated `lstrip("#")` would collapse it to — which the
    caller would then read as "no argument given" and act on the whole room.
    """
    text = text.strip()
    if text.startswith("#"):
        text = text[1:]
    # `isdecimal` admits non-ASCII digits ('٥' is 5), which is harmless — it
    # resolves to a real id and every caller still checks ownership — but the
    # ASCII test is the one a reader expects here.
    if not text.isascii() or not text.isdecimal():
        return None
    if len(text) > _MAX_TASK_ID_DIGITS:
        return None
    return int(text)


# What `!stop` can act on.
_STOPPABLE_STATUSES = ("running", "locked", "pending_confirmation", "pending")


def _stop_usage() -> str:
    return (
        "Usage: `!stop` cancels your task in this room, or "
        "`!stop <task-id>` a specific one. `!status` lists the ids."
    )


def _stop_listing(rows) -> str:
    """One addressable line per task: the id, and what kind of task it is.

    **No prompt text, deliberately.** This listing answers a bare `!stop` typed
    in a room with nothing to stop, so every task on it is by definition in
    some *other* room — and the reply is posted into the room the command was
    typed in, which on Talk can have other people in it. Rendering previews here
    would read one room's prompts out in another. Two of them would be worse
    still: a task parked in `pending_confirmation` holds the *withheld* body of
    an unapproved inbound email in `tasks.prompt`, which is the one string
    `confirmations.describe` exists not to print.

    The id is all the listing has to carry, because the id is what `!stop <id>`
    takes; `!status` is the surface that says what each task is, and it answers
    in the asker's own room.
    """
    lines = []
    for row in rows:
        tag = (
            "" if row["source_type"] in PERSON_SOURCE_TYPES
            else f" [{row['source_type']}]"
        )
        lines.append(f"- `#{row['id']}`{tag}")
    return "\n".join(lines)


def stop_task(
    conn: sqlite3.Connection, config: Config, task_id: int,
) -> Literal["cancelled", "cancelling"] | None:
    """Stop a task that is queued or runs, for `!stop` and the web's Stop.

    ``"cancelled"``: the task was ``pending``, waiting for a worker or for its
    retry, and is over. Nothing reads ``cancel_requested`` on such a row, so the
    flag alone would leave the next attempt to run (ISSUE-1485).
    ``"cancelling"``: a worker has it and was told; its attempt ends the task.
    None: neither, so nothing was changed. A parked question is the caller's,
    since the two surfaces differ on who may decline one.

    Commits, so that a signalled worker reads the flag.
    """
    if not db.cancel_pending_task(conn, task_id):
        # Still in the transaction the update above opened, so the row cannot
        # go back to `pending` in between.
        row = conn.execute(
            "UPDATE tasks SET cancel_requested = 1 "
            "WHERE id = ? AND status IN ('locked', 'running') RETURNING worker_pid",
            (task_id,),
        ).fetchone()
        conn.commit()
        if row is None:
            return None
        # The whole group, since the CLI's children are where the work is
        # (ISSUE-257). `worker_pid` is cleared on every way out of `running`, so
        # a row outside these two statuses may name a pid the OS has reused.
        # Only the scheduler's own process signals; from the web container the
        # flag carries the stop (ISSUE-701).
        if row["worker_pid"]:
            signal_task_worker(row["worker_pid"], signal.SIGTERM)
        return "cancelling"

    db.log_task(conn, task_id, "info", "Task cancelled by user before its next attempt")
    task = db.get_task(conn, task_id)
    if task.scheduled_job_id:
        from .scheduler import _stop_spent_once_job
        _stop_spent_once_job(conn, config, task)
    conn.commit()

    # What the worker does for a cancelled attempt, as no worker will.
    # The attempt that just failed may still store its retry notice after these;
    # the chat reads a log only up to `done`.
    if config.scheduler.event_log_enabled:
        db.append_task_event(conn, task_id, "cancelled")
        db.append_task_event(
            conn, task_id, "done", {"stop_reason": "cancelled", "duration_seconds": 0},
        )
    db.delete_task_events_by_kind(conn, task_id, "text_delta")
    db.delete_task_events_by_kind(conn, task_id, "thinking")
    db.drop_pending_steers(conn, task_id)
    return "cancelled"


def _cancel_one(ctx: CommandContext, task_id: int) -> str:
    """Cancel one task and return the acknowledgement line.

    **Reads the row itself and branches on what it read.** Taking the caller's
    status as an argument looks like a saved query and is a race: both callers
    select first, so a row that moves in the gap is handled by the wrong arm.
    The costly direction is `pending_confirmation` -> `running`, where
    `db.cancel_task` has no status predicate — it would flip a *running* task to
    `cancelled` and return before the kill, leaving the worker alive with
    `cancel_requested` never set, so nothing downstream would stop it either.
    One read, one dispatch.

    A `pending_confirmation` task is **declined**, not flagged, through the same
    verb as the web's cancel: `cancel_requested` is read for a live attempt
    alone, so a flagged park would wait out its two hours.

    Where `!more` would refuse to show the task, the line carries the id alone,
    for the reason `_stop_listing` gives.
    """
    from . import confirmations

    conn = ctx.conn
    task = db.get_task(conn, task_id)
    id_only = task is not None and bool(
        _task_refusal(ctx, task) or _left_group_room_refusal(conn, ctx.user_id, task)
    )
    if task is not None and task.status == "pending_confirmation":
        # `describe`, never the prompt: for a gated email `tasks.prompt` is the
        # withheld body, and this is the label rule `.claude/rules/notifications.md`
        # already settled for the same object.
        label = confirmations.describe(conn, task)
        confirmations.decline(conn, task, by=ctx.surface)
        conn.commit()
        return f"Discarded task #{task_id}." if id_only else f"Discarded task #{task_id}: {label}"

    outcome = stop_task(conn, ctx.config, task_id) if task is not None else None
    if outcome is None:
        # Reachable as a race — the row finished or was reaped between the
        # caller's select and this read. Say so rather than acknowledging a
        # cancellation that did not happen, the rule `cmd_confirm` states for
        # its own acks: key the reply on what happened, not on what was asked.
        return f"Task #{task_id} is no longer active."
    verb = "Cancelled" if outcome == "cancelled" else "Cancelling"
    if id_only:
        return f"{verb} task #{task_id}."
    return f"{verb} task #{task_id}: {confirmations.describe_prompt(task.prompt)}"


@command(
    "stop",
    "Cancel your task in this room: `!stop`, or `!stop <task-id>` for a "
    "specific one",
    weak="checked",
)
async def cmd_stop(ctx: CommandContext):
    """Cancel a task — the one in this room, or one named by id.

    **Bare `!stop` is room-scoped** (ISSUE-487). It used to take the user's
    newest active task *anywhere*, which on a deployment running background jobs
    is a race the user cannot see: a scheduled task queued between their message
    and their `!stop` wins the `ORDER BY created_at DESC` and is cancelled
    instead, invisibly, because a background task is in no room. Five seconds
    was the whole margin in the reported incident. `!steer` — advertised
    alongside this command as the other way to interrupt a run — has always
    resolved the room and filtered on it, and the two disagreeing about what
    "your running task" means is the defect.

    A task that runs, or waits for an answer, goes before one that is queued.

    **An idle room does not widen to the user.** That fallback is the old
    behaviour wearing a safer name, so the reply lists the ids instead and lets
    the user aim, the way `!confirm` answers an ambiguous bare invocation.

    **`!stop <task-id>` is deliberately not room-scoped**: killing a runaway
    background job is the case an explicit id exists for. It was parsed and
    thrown away before — `parse_command` split it out and this handler never
    read `ctx.args` — so typing a target made the outcome less predictable
    rather than more, and so did any trailing word (`!stop please` cancelled).
    """
    config, conn, user_id = ctx.config, ctx.conn, ctx.user_id

    raw = ctx.args.strip()
    if raw:
        target_id = parse_task_id(raw)
        if target_id is None:
            return _stop_usage()

        task = db.get_task(conn, target_id)
        # One message for "no such task" and "not yours", so the command cannot
        # be used to probe which task ids exist — `!confirm` draws the same line
        # over the same question. "Already finished" is told apart, because it
        # is about a task the user demonstrably knows of and the remedy differs.
        if task is None or (
            task.user_id != user_id and not config.is_admin(user_id)
        ):
            return f"Task #{target_id} isn't yours to stop."
        # A weak surface stops only its own room's task: no admin reach, no
        # other room.
        if ctx.weak and not _task_in_this_room(ctx, task):
            return _weak_refusal(ctx, "Stopping a task in another room")
        if task.status not in _STOPPABLE_STATUSES:
            return f"Task #{target_id} is already {task.status}."
        # The admin exemption covers cancelling somebody's *running* task —
        # a runaway background job is what an operator needs to reach. It stops
        # at a held one: discarding another user's `pending_confirmation` task
        # throws away an inbound email they have not read yet and closes their
        # notification row, and `!confirm` — the command that exists to answer
        # those — has no admin exemption at all, scoping to
        # `pending_for_user(conn, user_id)`. Reaching it through `!stop` would
        # be a back door onto an action the front door refuses.
        if task.user_id != user_id and task.status == "pending_confirmation":
            return (
                f"Task #{target_id} is waiting on {task.user_id} to answer it. "
                "Only they can discard it."
            )
        return _cancel_one(ctx, task.id)

    # Room-scoped, resolving a per-surface ref onto the canonical token the task
    # stored — Talk hands `dispatch` its own conversation token, web hands the
    # canonical one already. Exactly what `cmd_steer` does, for the same reason.
    room_token = _room_token(ctx)

    # No shipped caller passes an empty token, but `dispatch` neither defaults
    # nor validates it, so the invariant lives in four transports. An empty
    # value here would match the `conversation_token = ''` rows that heartbeat
    # and briefing settings produce, and cancel a background task — the exact
    # bug this command is being fixed for. One line, locally.
    row = None
    if room_token:
        row = conn.execute(
            f"""
            SELECT id FROM tasks
            WHERE user_id = ? AND conversation_token = ?
              AND status IN ({", ".join("?" * len(_STOPPABLE_STATUSES))})
            ORDER BY status = 'pending', created_at DESC LIMIT 1
            """,
            (user_id, room_token, *_STOPPABLE_STATUSES),
        ).fetchone()
    if row:
        return _cancel_one(ctx, row["id"])
    if ctx.weak:
        # The listing below reads across rooms, and a weak surface could not
        # stop any of them.
        return "No active task in this room."

    others = conn.execute(
        f"""
        SELECT id, source_type FROM tasks
        WHERE user_id = ?
          AND status IN ({", ".join("?" * len(_STOPPABLE_STATUSES))})
        ORDER BY created_at ASC
        """,
        (user_id, *_STOPPABLE_STATUSES),
    ).fetchall()
    if not others:
        return "No active task to cancel."
    return (
        f"No active task in this room. You have {len(others)} running or "
        f"waiting elsewhere:\n{_stop_listing(others)}\n\n"
        "Cancel one with `!stop <task-id>`, or `!status` to see what they are."
    )


# `!confirm` verbs, keyed by the alias the user typed. A bare `!confirm` is an
# approval; the decline spellings are listed so `!no` reaches the same handler.
_DECLINE_ALIASES = frozenset({"no", "n", "decline", "reject"})
# Trailing words a user may append instead of using an alias: `!confirm 41 no`.
_VERB_WORDS = {
    "yes": "approve", "y": "approve", "ok": "approve", "approve": "approve",
    "confirm": "approve", "trust": "trust",
    "no": "decline", "n": "decline", "cancel": "decline", "decline": "decline",
    "reject": "decline",
}



def parse_confirm_words(invoked_as: str, args: str) -> tuple[int | None, str] | str:
    """Read `!confirm`'s arguments as ``(task id or None, verb)``, or a refusal.

    The verb is ``approve``, ``decline`` or ``trust``. Shared by `cmd_confirm`
    and the emailed answer (ISSUE-649), so the two cannot read one line
    differently. ``trust`` after ``yes`` is one answer, the "yes trust" the
    request offers; any other pair of different verbs is refused, never
    resolved: last-word-wins made `!no 41 trust` approve *and* trust, resolving
    an ambiguous input towards approval on a gate that holds untrusted mail.
    """
    words = args.split()
    target_id: int | None = None
    if words:
        # A leading word that parses as an id is the target; anything else is a
        # verb and falls through to `_VERB_WORDS` below.
        parsed = parse_task_id(words[0])
        if parsed is not None:
            target_id = parsed
            words.pop(0)

    spoken = "decline" if invoked_as in _DECLINE_ALIASES else None
    for word in words:
        mapped = _VERB_WORDS.get(word.lower())
        if mapped is None:
            return (
                f"Don't know what `{word}` means here. Try `!confirm <task-id>`, "
                "`!confirm <task-id> no`, or `!confirm <task-id> trust`."
            )
        if {spoken, mapped} == {"approve", "trust"}:
            spoken = "trust"
            continue
        if spoken is not None and mapped != spoken:
            return (
                f"`!{invoked_as} … {word}` says two different things. "
                "Use `!confirm <task-id>` to approve, `!confirm <task-id> no` to "
                "discard, or `!confirm <task-id> trust` to approve and trust the "
                "sender."
            )
        spoken = mapped
    return target_id, spoken or "approve"

@command(
    "confirm",
    "Answer a held task: `!confirm`, `!confirm <task-id>`, `!confirm <id> no`, "
    "`!confirm <id> trust`. `!yes` / `!no` are shorthands",
    weak="checked",
)
async def cmd_confirm(ctx: CommandContext):
    """Approve or decline a task parked in `pending_confirmation`, from any surface.

    This is the surface-agnostic half of the confirmation loop (ISSUE-241).
    Talk had one — a plain "yes" intercepted by `handle_confirmation_reply` —
    and no other surface had any, so a gated inbound email was unanswerable
    from web chat: typing "yes" there just started a new task.

    A bare invocation acts only when exactly **one** question is open. With
    several it lists them and does nothing: the held task is untrusted inbound
    mail, and approving the wrong one is precisely the misfire the gate exists
    to prevent.
    """
    from . import confirmations

    # Every answer names the held mail's sender and subject, and the open set
    # spans the user's rooms. A shared room's own questions are asked in the
    # asker's own private chat.
    refusal = _private_only(ctx, "your held questions")
    if refusal is not None:
        return refusal

    conn, user_id = ctx.conn, ctx.user_id
    parsed_words = parse_confirm_words(ctx.invoked_as, ctx.args)
    if isinstance(parsed_words, str):
        return parsed_words
    target_id, verb = parsed_words

    weak = ctx.weak
    if verb == "trust":
        refusal = _weak_refusal(ctx, "Trusting a sender")
        if refusal is not None:
            return refusal

    pending = confirmations.pending_for_user(conn, user_id)
    if weak:
        # A weak surface sees only its own chat's questions (#1127): another
        # surface's is not listed, not counted toward the lone-question rule,
        # and naming one gets the same not-waiting answer as any other miss.
        pending = [t for t in pending if confirmations.asked_on_surface(conn, t, ctx.surface)]
    if not pending:
        return "Nothing is waiting for your confirmation."

    if target_id is not None:
        task = next((t for t in pending if t.id == target_id), None)
        if task is None:
            # Deliberately one message for "no such task", "not yours" and
            # "already answered": the command must not become an oracle for
            # which task ids exist, and the three are the same to the user.
            return (
                f"Task #{target_id} isn't waiting for your confirmation. "
                f"Open right now:\n{confirmations.format_listing(conn, pending)}"
            )
    elif len(pending) == 1:
        task = pending[0]
    else:
        # Nothing decided, so nothing recorded — same rule as the bare-answer
        # path on both surfaces.
        return confirmations.ambiguity_listing(conn, pending)

    if weak and verb == "approve" and not confirmations.weak_surface_may_approve(
        conn, task, ctx.surface,
    ):
        return confirmations.WEAK_APPROVAL_REFUSAL

    if task.whatsapp_confirmation_request_id:
        from istota.relay import relays as message_relays
        from istota.relay.requests import RequestError
        try:
            origin = message_relays.private_origin(conn, ctx.config, actor_user_id=user_id,
                                                   surface=ctx.surface, conversation_token=ctx.conversation_token)
            await message_relays.verify_private_audience(ctx.config, actor_user_id=user_id, origin=origin)
            message_relays.validate_origin(conn, ctx.config, actor_user_id=user_id, origin=origin)
        except RequestError:
            return "Confirm relay questions from a verified private conversation."

    # The wording stays addressed — `#id` and a label — rather than adopting the
    # bare "Confirmed." a natural-language answer gets. This command exists to
    # answer a *named* question, most often one of several, so saying which one
    # was answered is the whole point of having typed it.
    label = confirmations.describe(conn, task)
    if verb == "decline":
        confirmations.decline(conn, task, by=ctx.surface)
        return _record_confirm_exchange(
            ctx, f"Declined #{task.id} — {label}. Nothing was run.",
            task.id,
        )

    try:
        trusted = confirmations.approve(
            conn, task, trust_sender=(verb == "trust"), config=ctx.config,
            by=ctx.surface,
        )
    except confirmations.RoomSwitchedOff:
        return _record_confirm_exchange(
            ctx, f"Cancelled #{task.id} — {label}. {confirmations.SWITCHED_OFF_ACK}",
            task.id,
        )
    except confirmations.WeakSurfaceRefused:
        return confirmations.WEAK_APPROVAL_REFUSAL
    if db.get_task(conn, task.id).status == "cancelled":
        return _record_confirm_exchange(ctx, confirmations.CANCELLED_APPROVAL_ACK, task.id)
    if trusted:
        return _record_confirm_exchange(
            ctx,
            f"Confirmed #{task.id} — {label}. Future mail from this sender is "
            "processed without asking.",
            task.id,
        )
    # Deliberately keyed on what happened, not on what was asked: `trust` on a
    # task with no recorded sender trusts nobody, and claiming otherwise would
    # leave the user believing a control is in place that isn't.
    return _record_confirm_exchange(
        ctx, f"Confirmed #{task.id} — {label}. Running it now.",
        task.id,
    )


# Surfaces whose `role='user'` rows the web transcript actually renders
# (`TRANSCRIPT_SURFACE_FILTER`). Recording an answer from anywhere else stores
# an invisible question above a visible ack, which is worse than storing
# nothing — a CLI or REPL `!confirm` therefore leaves no transcript row.
#
# Imported rather than copied: this was a hand copy of `db`'s tuple, and the
# two had to be read side by side to be seen as one thing. It is **not**
# `surfaces.is_room_member`, and the difference is exactly email: the question
# is "may this surface deposit a `role='user'` row at all" (member plus guest),
# not "does this surface own rooms". The set happening to equal the room-role
# set plus the one guest is a coincidence, and its domain is `source_type`
# values rather than surface names — see the declaration in `db.py`.
_TRANSCRIPT_SURFACES = db.TRANSCRIPT_SURFACES

# The two members of that tuple whose inbound path records a `!command` as a
# user turn before dispatching it (`transport.ingest.record_phone_turn` with
# `record_only=True`), in the user's own phone room only, so a writer here must
# not store the same turn again (`routing.is_private_phone_room`).
_PHONE_SURFACES = ("sms", "whatsapp")


def _record_confirm_exchange(
    ctx: CommandContext, reply: str, task_id: int,
) -> "CommandResult":
    """Commit the answer and leave it in the room transcript.

    A confirmation is an authorization decision, so the exchange is durable
    however it was given — typed as `!confirm` here, or as a bare "yes" through
    `confirmations.parse_answer` on either surface. Without this the two ways
    of answering the same question leave different records, and the answer is
    gone on the next reload. Usage errors ("nothing is waiting", an unknown id)
    and the ambiguity listing deliberately do not record: neither decides
    anything.

    SMS and WhatsApp are the exception. Their webhook stores the typed command
    as a turn before dispatch, and writes whatever this returns beside it after
    the send, usage errors included, best-effort like every phone command reply.
    The durable record there is the stored turn and the task's own state.

    The message ids ride back on `result_data` under the same
    `confirmation_answered` kind the bare-answer path uses, because the web
    client stamps them onto the rows it has already drawn. Without that, the
    room stream's echo of the two stored rows appends a second copy of each —
    they carry no task id, so `msg_id` is the only dedup key available.
    """
    from . import confirmations

    # **Deliberately not `surfaces.is_room_member`**, unlike the `!steer` and
    # `!retry` writes in this same file. The question here is "may this surface
    # deposit a `role='user'` row in a room at all", which admits email — a
    # `guest` that joins a room's transcript without owning one. Reading the
    # ownership predicate would return False for email and stop an email
    # `!confirm` recording the exchange this function's docstring calls a
    # durable authorization record.
    if ctx.surface not in _TRANSCRIPT_SURFACES:
        ctx.conn.commit()
        return CommandResult(handled=True, text=reply)

    room_token = (
        db.resolve_room_token(ctx.conn, ctx.surface, ctx.conversation_token)
        or ctx.conversation_token
    )
    if ctx.surface in _PHONE_SURFACES:
        # The webhook already stored the typed `!confirm` as a user turn, and
        # writes this reply beside it after the send, as it does every phone
        # command's reply (`notifications.mirror_phone_command_reply`). Writing
        # it here too would put the ack in the transcript twice.
        ctx.conn.commit()
        return CommandResult(handled=True, text=reply)
    user_msg_id, system_msg_id = confirmations.record_exchange(
        ctx.conn, room_token,
        answer_text=f"!{ctx.invoked_as} {ctx.args}".strip(),
        ack=reply, origin_surface=ctx.surface, answered_by=ctx.user_id,
    )
    ctx.conn.commit()
    return CommandResult(
        handled=True,
        text=reply,
        data={
            "kind": "confirmation_answered",
            "user_msg_id": user_msg_id,
            "system_msg_id": system_msg_id,
            **confirmations.answered_data(ctx.conn, task_id),
        },
    )


# Max steers that may sit `pending` (undrained) on one task at once. A steer is
# cheaper than a task and rate-limiting it defeats rapid course-correction, so
# we cap *depth* rather than throttle per minute (see the !steer spec).
_MAX_PENDING_STEERS = 10

# What opens the live preview of a note. `webui.app._load_task_events` knows the
# preview by it, since the kind is shared with progress that others may read.
STEER_PREVIEW_PREFIX = "↪️ Steering:"


def _steer_refusal(kind: str) -> str:
    """The refusal for a task whose brain can't be steered."""
    return (
        f"This task's brain (`{kind}`) can't be steered mid-flight. Use `!stop` "
        "to cancel, or wait for it to finish and reply normally."
    )


def _is_single_cli_request(conn: sqlite3.Connection, task_id: int, kind: str) -> bool:
    """Whether the task is one text-only request to the `claude` CLI, which
    never reads the steer feed. Native reads it on a run without tools too."""
    if kind != "claude_code":
        return False
    from .executor import task_is_tool_less

    task = db.get_task(conn, task_id)
    return task is not None and task_is_tool_less(task)


@command(
    "steer",
    "Steer your running task: `!steer <text>` — delivered to the model mid-run "
    "(doesn't restart it; `!stop` cancels)",
    weak="allowed",
)
async def cmd_steer(ctx: CommandContext):
    config, conn, user_id, args = ctx.config, ctx.conn, ctx.user_id, ctx.args

    text = args.strip()
    if not text:
        return "Usage: `!steer <text>` — send a note to your running task without restarting it."

    # Steering is room-scoped: you steer the task you're watching. Resolve the
    # canonical room token (a per-surface ref maps to it) so it matches the
    # task's stored conversation_token.
    room_token = db.resolve_room_token(conn, ctx.surface, ctx.conversation_token) \
        or ctx.conversation_token

    # The user's most recent running/locked task in *this* room. pending_confirmation
    # is excluded — answer those with a normal reply, not a steer. A weak surface
    # steers only a weak turn: a job whose room this is runs at the job's reach.
    rows = conn.execute(
        """
        SELECT id, source_type, brain FROM tasks
        WHERE user_id = ? AND conversation_token = ? AND status IN ('running', 'locked')
        ORDER BY created_at DESC
        """,
        (user_id, room_token),
    ).fetchall()
    row = None
    for candidate in rows:
        if not ctx.weak or _weak_turn_here(ctx, db.get_task(conn, candidate["id"])):
            row = candidate
            break
    if not row:
        return "No running task in this room to steer."
    task_id, source_type = row["id"], row["source_type"]

    # Resolve the brain as the executor does: the task's own pinned kind first
    # (`tasks.brain`), then `source_type_overrides`, then the deployment's.
    #
    # The row can still disagree with what runs: the breaker skipped the
    # primary, a reroute replaced it, or the operator widened `room_selectable`
    # after the task started. Both kinds read the feed, so this is wrong only
    # for a task without tools: rerouted to the CLI, it takes a note nobody
    # reads, which is dropped when it ends.
    resolved_kind = resolve_brain_kind(
        source_type, config.brain, override=row["brain"],
    ).kind
    if resolved_kind not in _STEERABLE_KINDS:
        return _steer_refusal(resolved_kind)
    if _is_single_cli_request(conn, task_id, resolved_kind):
        return (
            "This task is a single step and can't be steered. "
            "Wait for it to finish and reply normally."
        )

    # Depth cap (not a rate limit).
    pending = db.count_pending_steers(conn, task_id)
    if pending >= _MAX_PENDING_STEERS:
        return (
            f"Too many pending steers ({pending}) on task #{task_id} — let it "
            "catch up before sending more."
        )

    # Write the steer (its own committed transaction, like `!stop`'s flag flip).
    db.add_task_steer(conn, task_id, text, user_id, ctx.surface)

    # Record the steer durably in the room transcript so it shows in time order
    # (between the prompt and the eventual result) after a reload. task_id is
    # left NULL: the unique (room, role, task_id) index reserves the per-task user
    # slot for the original prompt. `steered_task_id` is what keeps the row from
    # reading as an unanswered turn: the history readers attach it to the turn it
    # steered (`db.with_steer_notes`). Room surfaces only; best-effort.
    #
    # The ownership question, unlike `_record_confirm_exchange`'s gate a few
    # hundred lines up: this write needs a room the surface owns to write into,
    # so email — a `guest` — is out, and was before the predicate had a name.
    # In a private phone room the webhook has already stored `!steer <note>`
    # as the turn, so a second row would show the steer twice.
    phone_turn_recorded = False
    if ctx.surface in _PHONE_SURFACES:
        from .transport.routing import is_private_phone_room

        phone_turn_recorded = is_private_phone_room(conn, ctx.surface, user_id, room_token)
    if is_room_member(ctx.surface) and not phone_turn_recorded:
        try:
            if db.get_room(conn, room_token) is not None:
                msg_id = db.add_message(
                    conn, room_token, role="user", body=text,
                    origin_surface=ctx.surface, task_id=None,
                    steered_task_id=task_id,
                    # A steer is a `task_id IS NULL` row like a confirmation
                    # answer, so nothing downstream can recover who typed it —
                    # and in a shared room the answer is not always the reader.
                    author_user_id=user_id,
                )
                conn.commit()
                # The id rides back for the same reason `!confirm`'s does: the
                # web client has already drawn its own row for what was typed,
                # and this stored row echoes over the room stream carrying no
                # task id — so `msg_id` is the only dedup key `appendStreamedRow`
                # has, and without the stamp the steer appears twice. The body
                # goes with it because the two differ: the client drew the whole
                # `!steer <note>` line, while what is stored (and what a reload
                # shows) is the note alone.
                ctx.result_data = {
                    "kind": "steer_recorded",
                    "task_id": task_id,
                    "user_msg_id": msg_id,
                    "body": text,
                }
        except Exception:
            logger.debug("steer transcript write failed", exc_info=True)

    # Surface the steer on the running task's live event log so a reconnecting
    # SSE client replays it and the live view shows it landed before the model
    # reacts. Best-effort — the real feedback is the model shifting in the stream.
    try:
        preview = text if len(text) <= 120 else text[:117] + "…"
        db.append_task_event(
            conn, task_id, "progress_text", {"text": f"{STEER_PREVIEW_PREFIX} {preview}"},
        )
    except Exception:
        logger.debug("steer event frame failed", exc_info=True)

    return f"Steering task #{task_id} — your note will reach the model at its next step."


def _room_token(ctx: CommandContext) -> str:
    """This context's canonical room token.

    The rooms registry is keyed by canonical token, so a per-surface ref has to
    be mapped before anything reads a room's standing defaults.
    """
    return (
        db.resolve_room_token(ctx.conn, ctx.surface, ctx.conversation_token)
        or ctx.conversation_token
    )


def _in_shared_room(ctx: CommandContext) -> bool:
    """Whether anyone but the user reads this command's reply, now or later.

    A room its group runs counts at any headcount: later members read its
    history (ISSUE-1248), the rule `rooms.scopes.ambient_memory_off` keeps.
    An unreadable roster reads as shared.
    """
    from istota.rooms.private_replies import is_shared_room

    if ctx.conn is None:
        # A context built without a connection (CLI, REPL) names no room.
        return ctx.is_group_chat
    try:
        token = _room_token(ctx)
        if db.is_group_run_room(db.get_room(ctx.conn, token)):
            return True
        return is_shared_room(ctx.conn, token, is_group_chat=ctx.is_group_chat)
    except Exception:  # noqa: BLE001 — fail toward the refusal
        logger.warning("could not read the audience of %s", ctx.conversation_token, exc_info=True)
        return True


def _private_only(ctx: CommandContext, what: str) -> str | None:
    """The refusal for a personal reply asked for in a shared room, else None.

    On Talk a command's reply is posted into the conversation, so in a group
    everyone reads it (ISSUE-609). The refusal holds on every surface, since the
    request itself was seen. An incognito room refuses too, since these replies
    would carry the user's memory and other rooms into it.
    """
    if _in_shared_room(ctx) or _in_incognito_room(ctx):
        return f"Use your private chat with me to see {what}."
    return None


def _in_incognito_room(ctx: CommandContext) -> bool:
    if ctx.conn is None:
        return False
    try:
        return db.room_is_incognito(ctx.conn, _room_token(ctx))
    except Exception:  # noqa: BLE001 — fail toward the refusal
        logger.warning("could not read the room %s", ctx.conversation_token, exc_info=True)
        return True


def _task_refusal(ctx: CommandContext, task: "db.Task") -> str | None:
    """The refusal for showing ``task`` here, else None.

    A shared room may see its own turns. A task from another room, from before
    the room was shared, or a job whose answer the room was not given, is the
    user's own: its trace and prompt can hold more than the transcript shows.
    """
    conn = ctx.conn
    here = db._canonical_room_token(conn, _room_token(ctx))
    task_room = (
        db._canonical_room_token(conn, task.conversation_token)
        if task.conversation_token else None
    )
    if task_room == here and not (
        _in_shared_room(ctx) and (
            db.turns_before_sharing(conn, here, [task.id])
            or db.unposted_jobs(conn, here, [task.id])
        )
    ):
        return None
    if task.incognito:
        return f"Task #{task.id} not found."
    return _private_only(ctx, "that task")


def _task_in_this_room(ctx: CommandContext, task: "db.Task") -> bool:
    """Whether ``task`` is the user's own and its conversation is this room."""
    if task.user_id != ctx.user_id or not task.conversation_token:
        return False
    conn = ctx.conn
    here = db._canonical_room_token(conn, _room_token(ctx))
    return db._canonical_room_token(conn, task.conversation_token) == here


def _weak_turn_here(ctx: CommandContext, task: "db.Task") -> bool:
    """Whether a weak surface may reach ``task``: a weak turn in this room.

    A scheduled job whose room is the SMS room runs at the job's reach, so a
    text may neither steer it nor read its trace (#1127). A chain that cannot
    be read is not reachable.
    """
    from istota.rooms.scopes import is_weak_turn

    if not _task_in_this_room(ctx, task):
        return False
    try:
        return is_weak_turn(ctx.conn, task)
    except Exception:  # noqa: BLE001 — fail toward the refusal
        logger.warning("could not read whether task %s is a weak turn", task.id, exc_info=True)
        return False


def _left_group_room_refusal(conn, user_id: str, task: "db.Task") -> str | None:
    """The refusal for a command that would write into, or read the output of,
    a task in a group room its author or ``user_id`` is not let into, else None.

    A task id reaches from any room, so without this a removed member's
    private room is a way back into the group room's transcript. The actor is
    asked too: being an admin grants no group membership (ISSUE-811).
    """
    from .groups.rooms import task_delivery_refused

    if task_delivery_refused(conn, task):
        who = "you are" if task.user_id == user_id else "its author is"
        return f"Task #{task.id} is in a group room {who} no longer a member of."
    if not db.group_room_admits(conn, task.conversation_token, user_id):
        return f"Task #{task.id} is in a group room you are not a member of."
    return None


def _ctx_brain(ctx: CommandContext):
    """The brain a new task from this context would run under.

    ``ctx.surface`` stands in for the task's ``source_type``: for the two room
    surfaces the two strings are the same value (``record_inbound`` is handed
    ``source_type="talk"`` / ``"web"`` from the same surface), and a surface with
    no room has no room brain to find either way.
    """
    return brain_for_room(ctx.config, ctx.conn, _room_token(ctx), ctx.surface)


#: How many models `!models all <provider>` lists before it says how many more.
_MODELS_LIST_CAP = 200


@command(
    "models",
    "List the model aliases and the models you can pick, by provider "
    "(admins: `!models all <provider>` for a provider's whole list)",
    weak="allowed",
)
async def cmd_models(ctx: CommandContext):
    # The room's own brain, not the deployment default: offering a room names it
    # cannot run is the same defect as writing one, one step earlier.
    room_brain_config = _ctx_brain(ctx)
    brain = make_brain(room_brain_config)
    is_admin = ctx.config.is_admin(ctx.user_id)
    args = ctx.args.strip().split()
    if args and args[0].lower() == "all":
        if not is_admin:
            return "Only an admin can list a provider's whole model list. `!models` shows what you can pick."
        if len(args) < 2:
            return "Usage: `!models all <provider>`."
        return _models_all(ctx.config, room_brain_config.kind, args[1].lower())

    lines = ["**Model aliases**", "", "Use `!model <name> <prompt>` to override the model for a single task.", ""]
    for alias, model, effort in brain.list_aliases():
        if model is None:
            target = "(no override — use default)"
        elif effort:
            target = f"`{model}` + effort `{effort}`"
        else:
            target = f"`{model}`"
        lines.append(f"- `{alias}` → {target}")
    lines.extend(_models_by_provider(
        ctx.config, room_brain_config.kind, is_admin,
        provider=room_provider(ctx.conn, _room_token(ctx)),
    ))
    lines.append("")
    lines.append(
        "Append `:low|:medium|:high|:xhigh|:max` to any name to set effort, "
        "e.g. `!model opus:high`."
    )
    return "\n".join(lines)


def runnable_models(config: Config, kind: str) -> list:
    """The catalogue's current models the brain ``kind`` can run, in order."""
    from .brain._resolve import config_providers, native_provider_id, native_reach_ids
    from .llm.catalog import current_catalogue
    from .llm.providers import brain_can_run

    providers = config_providers(config)
    native = native_provider_id(config)
    reach = native_reach_ids(config)
    return [
        info for info in current_catalogue().models()
        if not info.deprecated
        and brain_can_run(kind, info.ref, providers, native_provider=native, native_reach=reach)
    ]


def _models_by_provider(
    config: Config, kind: str, is_admin: bool, *, provider: str | None = None,
) -> list[str]:
    """`!models`' model section: the viewer's set, grouped by provider.

    A non-admin sees the enabled models of the room's provider (``provider``,
    the stored column; D22). An admin sees every provider the room's brain
    can run, enabled models marked, and a count of the rest per provider with
    the command that lists them (D9).
    """
    from .brain._resolve import effective_provider, enabled_patterns, enabled_refs
    from .llm.catalog import current_catalogue

    enabled = set(enabled_refs(current_catalogue(), enabled_patterns(config)))
    current = effective_provider(config, kind, provider)
    groups: dict[str, list] = {}
    for info in runnable_models(config, kind):
        if not is_admin and current and info.provider != current:
            continue
        groups.setdefault(info.provider, []).append(info)
    lines: list[str] = []
    for provider in sorted(groups):
        picked = [i for i in groups[provider] if i.ref in enabled]
        others = len(groups[provider]) - len(picked)
        if not picked and not (is_admin and others):
            continue
        lines += ["", f"**{provider}**"]
        for info in picked:
            label = f" ({info.name})" if info.name and info.name != info.id else ""
            mark = " · enabled" if is_admin else ""
            lines.append(f"- `{info.ref}`{label}{mark}")
        if is_admin and others:
            lines.append(f"- {others} more: `!models all {provider}`")
    if not lines:
        return ["", "No models to pick beyond the aliases."]
    return ["", "**Models**", *lines]


def _models_all(config: Config, kind: str, provider: str) -> str:
    """`!models all <provider>`, for an admin: every current model of it."""
    from .brain._resolve import enabled_patterns, enabled_refs
    from .llm.catalog import current_catalogue

    enabled = set(enabled_refs(current_catalogue(), enabled_patterns(config)))
    models = [i for i in runnable_models(config, kind) if i.provider == provider]
    if not models:
        return f"No models of `{provider}` that this room's brain can run."
    models.sort(key=lambda i: (i.ref not in enabled, i.ref))
    lines = [f"**{provider}** ({len(models)} models)", ""]
    for info in models[:_MODELS_LIST_CAP]:
        mark = " · enabled" if info.ref in enabled else ""
        lines.append(f"- `{info.ref}`{mark}")
    if len(models) > _MODELS_LIST_CAP:
        lines.append(f"- and {len(models) - _MODELS_LIST_CAP} more")
    return "\n".join(lines)


# Effort levels the CLI brains accept — the set is the single source of truth in
# ``brain._aliases.EFFORT_LEVELS`` (imported at top); this ordered tuple is just
# the display order for usage messages. `!room effort <level>` validates against
# it; the brain silently drops effort for models that don't support it.
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
assert set(_EFFORT_LEVELS) == set(EFFORT_LEVELS), (
    "commands._EFFORT_LEVELS drifted from brain._aliases.EFFORT_LEVELS"
)


def _room_effort_usage() -> str:
    levels = ", ".join(f"`{lvl}`" for lvl in _EFFORT_LEVELS)
    return f"Usage: `!room effort <level>` (or `default` to clear). Levels: {levels}."


def _describe_room_default(model: str | None, effort: str | None) -> str:
    if not model and not effort:
        return "This room uses the instance default model."
    parts = []
    if model:
        parts.append(f"model `{model}`")
    if effort:
        parts.append(f"effort `{effort}`")
    return "Room default: " + " + ".join(parts) + "."


def _outgoing_namespace(config: Config, source_type: str, outgoing: str) -> str | None:
    """The namespace `rooms.model` was resolved in, inferred from the room's kind.

    **The fallback, not the answer.** Since ISSUE-420 the namespace is recorded
    beside the model when it is written, and `_clear_pin_across_namespaces`
    prefers that fact; this runs only for a row written before that column
    existed, where the kind is the only evidence there is.

    Deliberately **not** routed through `resolve_brain_kind`. That function
    refuses an override the operator has since dropped from the allowlist, so
    routing the outgoing kind through it answers with the namespace of the
    *deployment default*.

    The worked example this docstring used to give for that — a room pinned to
    `native`, dropped from the allowlist, then moved to `claude_code` — is no
    longer a case this function decides, and it was the wrong way round. Where
    the pin was refused, `brain_for_room` resolved the alias against the lane,
    so the stored id is `anthropic` and keeping it is correct; inferring
    `openai_compat` from the kind is what would have thrown it away. Recording
    the namespace is what settles it, because the two writes — one made while
    the kind was admitted, one after — leave identical rows. What this function
    still answers correctly is the case it was really built for: a pin written
    while the kind *was* admitted, which is genuinely in that kind's namespace
    and which `resolve_brain_kind`'s refusal would misreport.

    Only an *unknown* kind yields None, which the caller reads as "not
    established" and therefore clears. Since ISSUE-417 this is a lookup, so a
    known kind that this host cannot currently *build* — a misconfigured
    `[brain.native]`, a missing `claude` — still answers with its namespace and
    a same-namespace pin is kept where it used to be cleared. That narrowing is
    deliberate: a namespace is a property of the kind rather than of this host's
    ability to construct it, and clearing a pin that is still valid costs the
    user their setting for a reason that has nothing to do with portability.
    """
    kind = (outgoing or "").strip()
    if not kind:
        return _model_namespace(resolve_brain_kind(source_type, config.brain))
    if kind not in KNOWN_BRAIN_KINDS:
        return None
    return _model_namespace(dataclasses.replace(config.brain, kind=kind))


def _room_pin_admitted(config: Config, pinned: str) -> bool:
    """Whether ``resolve_brain_kind`` would admit this room's stored kind.

    Exactly its two refusal branches, and `room_selectable_kinds` already
    intersects against the buildable kinds, so this is the whole predicate. It
    is asked separately from "what is it running" because the two answers
    coincide by accident in one case that matters: a room pinned to the kind
    that is *already* the instance default, whose pin the operator has since
    dropped from the allowlist, runs that kind either way — but it is not
    pinned, so it still has failover.
    """
    return bool(pinned) and pinned in room_selectable_kinds(config.brain)


def _describe_room_brain(config: Config, room, surface: str) -> str:
    """One line for `!room`'s show branch: which brain this room runs.

    Deliberately short — `!brain` is where the whole resolution chain is
    explained. What this has to get right is the refused case: a room whose
    stored kind the operator has since dropped from `[brain] room_selectable`
    keeps the column but runs something else, and a line that only echoed the
    column would say the opposite of what happens.
    """
    pinned = (getattr(room, "brain", None) or "").strip()
    running = resolve_brain_kind(surface, config.brain, override=pinned or None).kind
    if not pinned:
        return f"Brain: `{running}` (inherited — set one with `!brain <kind>`)."
    if not _room_pin_admitted(config, pinned):
        return (
            f"Brain: this room is set to `{pinned}`, which the operator no "
            f"longer allows; it is running `{running}`."
        )
    return f"Brain: `{pinned}` (pinned to this room, so it does not fall back)."


def _describe_failover(config: Config, surface: str, pinned: str) -> str:
    """The failover line, for both `!brain` forms.

    A pinned room has none, by design (D12): the room named *this* brain, so a
    task that cannot run on it fails with the primary's own reason rather than
    answering from a different model. Worth saying plainly at the moment of
    choosing and at every subsequent read, because it is a real cost — a
    deployment that leans on `[brain] fallback` to absorb a usage limit loses
    that absorption in a pinned room.

    Note what a pinned room does *not* lose: the availability breaker still
    opens on a bad result and the operator is still alerted. What the pin
    removes is the reroute, so a task through an outage makes one doomed attempt
    rather than being skipped straight to a substitute that does not exist.
    """
    if pinned:
        return (
            f"Failover: none — this room is pinned to `{pinned}`, so a turn it "
            "cannot run fails with the real reason instead of answering from "
            "another brain. `!brain default` restores the inherited setting."
        )
    target = effective_fallback_kind(resolve_brain_kind(surface, config.brain))
    if target:
        return f"Failover: `{target}`, if the brain above is unavailable."
    return "Failover: none configured for this deployment."


# `!brain <kind>` is the room's own choice of brain, and it is the one command
# here that changes an *enforcement* posture rather than a preference: the CLI
# brains run the whole agent inside bubblewrap, while `native` runs the agent
# loop in the daemon process with its file confinement enforced in Python. So
# writing it is admin-gated and the kinds on offer are an operator allowlist,
# empty by default. Reading is never gated — every member of a shared room is
# entitled to know what their turns run under.
@command(
    "brain",
    "Show or set this room's brain: `!brain`, `!brain <kind>`, `!brain default` "
    "(admin-only to set; the operator chooses which kinds are offered)",
    weak="checked",
)
async def cmd_brain(ctx: CommandContext):
    config, conn, args = ctx.config, ctx.conn, ctx.args
    token = _room_token(ctx)
    room = db.get_room(conn, token)
    if room is None:
        return (
            "This room isn't registered yet — send a message first, then set "
            "its brain."
        )

    wanted = args.strip().lower()
    pinned = (room.brain or "").strip()

    if not wanted:
        running = resolve_brain_kind(
            ctx.surface, config.brain, override=pinned or None,
        ).kind
        by_lane = (config.brain.source_type_overrides or {}).get(ctx.surface)
        lines = [
            f"**Brain** — running `{running}` in this room", "",
            f"- This room: {f'`{pinned}`' if pinned else 'not set (inherits below)'}",
            f"- Rule for `{ctx.surface}` turns: "
            + (f"`{by_lane}`" if by_lane else "none"),
            f"- Instance default: `{config.brain.kind}`",
        ]
        admitted = _room_pin_admitted(config, pinned)
        if pinned and not admitted:
            lines.append(
                f"- This room's `{pinned}` is not in the operator's list of "
                "selectable brains, so it is being ignored."
            )
        lines += ["", _describe_failover(config, ctx.surface, pinned if admitted else "")]
        return "\n".join(lines)

    refusal = _weak_refusal(ctx, "Changing this room's brain")
    if refusal is not None:
        return refusal
    if not config.is_admin(ctx.user_id):
        return "Only an admin can change this room's brain. `!brain` shows what it runs."
    refusal = room_policy.settings_refusal(conn, token, ctx.user_id)
    if refusal:
        return refusal

    # `default` is checked ahead of the allowlist deliberately. Clearing is a
    # narrowing, so it needs no entry — and emptying `[brain] room_selectable`
    # is the documented way to switch the feature off, which is exactly how a
    # room ends up holding a pin nothing will honour. Gating the clear behind
    # the same check leaves that pin in place for good, with `!room` reporting
    # it as ignored on every read and no command able to remove it.
    if wanted == "default":
        if not pinned:
            return "This room already inherits its brain. Nothing to clear."
        cleared = _clear_pin_across_namespaces(
            config, conn, token, room,
            source_type=ctx.surface, outgoing=pinned, incoming=None,
        )
        db.set_room_brain(conn, token, None)
        running = resolve_brain_kind(ctx.surface, config.brain).kind
        return "\n".join([
            f"Room brain cleared — this room now inherits `{running}`.",
            *cleared,
            _describe_failover(config, ctx.surface, ""),
        ])

    selectable = room_selectable_kinds(config.brain)
    if not selectable:
        return (
            "Room brain selection is switched off on this deployment — the "
            "operator has not listed any kinds under `[brain] room_selectable`."
        )

    offered = ", ".join(f"`{k}`" for k in sorted(selectable))
    if wanted not in selectable:
        return (
            f"`{wanted}` isn't available for this room. "
            f"Selectable brains: {offered}. Use `default` to clear."
        )

    cleared = _clear_pin_across_namespaces(
        config, conn, token, room,
        source_type=ctx.surface, outgoing=pinned, incoming=wanted,
    )
    db.set_room_brain(conn, token, wanted)
    return "\n".join([
        f"Room brain set to `{wanted}` — every turn here now runs it.",
        *cleared,
        _describe_failover(config, ctx.surface, wanted),
    ])


def _clear_pin_across_namespaces(
    config: Config, conn, token: str, room, *,
    source_type: str, outgoing: str, incoming: str | None,
) -> list[str]:
    """D5 Rule 1: drop the room's model pin when the brain changes namespace.

    `rooms.model` holds a canonical id resolved in one brain's namespace, and
    the room does not store the alias that produced it — so an id that crossed
    from `anthropic` to `openai_compat` is not re-resolvable, only unrunnable.
    A move *within* a namespace keeps the pin, which is correct: the same id
    runs under both.

    Returns the lines to add to the reply, empty when nothing was cleared, so
    the caller says what it did rather than doing it silently. Writes nothing
    when there is no pin to lose. A room's provider (D22) is native's only, so
    a move to a CLI brain clears it too, with the model it named.

    Clears when either namespace could not be determined. That is the safe
    direction here and the opposite of this module's usual "behave as before":
    leaving a pin whose portability is unknown is the failure being prevented,
    while a cleared pin costs one command to set again.
    """
    provider_lines: list[str] = []
    stored_provider = (getattr(room, "provider", None) or "").strip()
    if stored_provider:
        incoming_kind = resolve_brain_kind(source_type, config.brain, override=incoming or None).kind
        if incoming_kind != "native":
            db.set_room_provider(conn, token, None)
            provider_lines.append(
                f"Its provider (`{stored_provider}`) was cleared — only a native room has one."
            )
    if not room.model:
        if provider_lines:
            return provider_lines
        # With no model pin there is nothing namespaced to lose: an effort level
        # on its own is a semantic rung every brain reads, so it survives the
        # change. This is the *only* case in which effort survives — below, it
        # goes with the model, because the two were set as a pair.
        return []
    # The recorded fact first, and the inference only for a row that predates
    # the column — the same preference `executor._pin_origin_namespace` applies,
    # and it has to be applied here too or the two readers of one row disagree
    # (ISSUE-420). `_outgoing_namespace` reads the *kind* the room named, which
    # is the origin only where that kind was admitted when the model was
    # written; where it was refused, `brain_for_room` resolved the alias in the
    # lane's namespace and `model_namespace` says so. Getting this wrong clears
    # a pin that is about to move within one namespace, and tells the user their
    # id belonged to the outgoing brain when it never did.
    before = (
        (getattr(room, "model_namespace", None) or "").strip()
        or _outgoing_namespace(config, source_type, outgoing)
    )
    after = _model_namespace(
        resolve_brain_kind(source_type, config.brain, override=incoming or None)
    )
    if before is not None and after is not None and before == after and not provider_lines:
        return []
    logger.info(
        "room %s: clearing model pin %r across a brain namespace change "
        "(%s -> %s)", token, room.model, before, after,
    )
    db.set_room_model_effort(conn, token, None, None)
    dropped = f"model default (`{room.model}`)"
    if room.effort:
        # Named too, because `set_room_model_effort` moves the pair and a reply
        # that mentioned only the model would under-report what it just did.
        dropped += f" and effort (`{room.effort}`)"
    return [
        *provider_lines,
        f"Its {dropped} was cleared — that id belongs to the previous brain's "
        "namespace. Set a new one with `!room model <alias>`.",
    ]


@command(
    "room",
    "Show or set this room's standing model/effort default: "
    "`!room`, `!room model <alias>`, `!room effort <level>`, "
    "`!room provider <id>` (admin, native rooms) "
    "(applies to every message here, on Talk and web; `default` clears)",
    weak="checked",
)
async def cmd_room(ctx: CommandContext):
    config, conn, args = ctx.config, ctx.conn, ctx.args
    # Resolve the canonical room token — the default lives on the shared rooms
    # registry, keyed by canonical token, so a per-surface ref must be mapped.
    token = _room_token(ctx)
    room = db.get_room(conn, token)
    parts = args.strip().split(maxsplit=1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub:
        # Every verb sets something, or (`notes`) reads about other rooms.
        what = {
            "notes": "Reading your notes about rooms",
            "deleted": "Switching me on in rooms you deleted",
        }.get(sub, "Changing this room's settings")
        refusal = _weak_refusal(ctx, what)
        if refusal is not None:
            return refusal

    if sub == "notes":
        return _room_notes(ctx, room, rest)

    if sub == "deleted":
        return _room_deleted(ctx, room, rest)

    if room is None:
        return "This room isn't registered yet — send a message first, then set its default."

    if not sub:
        # Read-only on the brain: `!brain` is the single writer, and this line
        # exists so somebody reading a room's settings sees which brain the
        # model figures below were resolved against.
        return "\n".join(filter(None, [
            _describe_room_default(room.model, room.effort),
            _describe_room_provider(config, conn, token, room, ctx.surface),
            _describe_room_brain(config, room, ctx.surface),
        ]))

    if sub == "provider":
        return _room_provider_command(ctx, token, room, rest)

    if sub in ("model", "effort"):
        refusal = room_policy.settings_refusal(conn, token, ctx.user_id)
        if refusal:
            return refusal

    if sub == "model":
        alias = rest.strip()
        # Resolved through the *room's* brain. A room pinned to a brain in
        # another model namespace must not have an id it cannot run written into
        # its standing default — that is not one bad turn, it is every turn in
        # the room until somebody notices.
        room_brain = make_brain(brain_for_room(config, conn, token, ctx.surface))
        # The namespace to record beside whatever this write stores. Taken from
        # the brain the alias is *actually* resolved against, which is not the
        # same as `room.brain`: `brain_for_room` refuses a kind the operator has
        # dropped from `[brain] room_selectable` and falls through to the lane,
        # so after such a change the id below belongs to the lane's namespace
        # while the column still names the refused kind (ISSUE-420).
        room_namespace = getattr(room_brain, "model_namespace", None)
        aliases = [a for a, _m, _e in room_brain.list_aliases()]
        if not alias:
            return (
                "Usage: `!room model <alias>` (or `default` to clear). "
                f"Aliases: {', '.join(f'`{a}`' for a in aliases)}."
            )
        if alias.lower() == "default":
            # The reserved `default` keyword always clears the room's model +
            # effort, independent of any operator override that may have given
            # the `default` alias a concrete resolution.
            db.set_room_model_effort(conn, token, None, None)
            return "Room model reset — this room now uses the instance default."
        # The selection is the sender's: an admin picks from the whole
        # catalogue, anyone else from `[models] enabled` (D9). What is stored
        # is the alias or the ref it matched, resolved again at each task (D6).
        from .brain._resolve import (
            ResolveError,
            describe_resolve_error,
            select_for_person,
        )

        picked = select_for_person(
            alias, config,
            kind=getattr(room_brain, "kind", None),
            provider=room.provider,
            is_admin=config.is_admin(ctx.user_id),
            allow_patterns=True,
        )
        if isinstance(picked, ResolveError):
            return (
                f"{describe_resolve_error(picked)} "
                f"Aliases: {', '.join(f'`{a}`' for a in aliases)}. "
                "`!models` lists what you can pick."
            )
        resolved = picked.resolution
        if resolved.brain_default and resolved.alias == "default":
            db.set_room_model_effort(conn, token, None, None)
            return "Room model reset — this room now uses the instance default."
        model = picked.model
        moved = ""
        if picked.provider_changed:
            # An admin's `provider/id` of another listed provider: split into
            # the two columns (D22).
            db.set_room_provider(conn, token, picked.provider)
            moved = f" Provider set to `{picked.provider or 'default'}`."
        typed_effort = split_effort(alias)[1]
        if typed_effort is not None:
            # A `:effort` on the selection is an explicit both-pick, so it
            # sets effort too.
            db.set_room_model_effort(
                conn, token, model, typed_effort, namespace=room_namespace,
            )
            effort = typed_effort
        else:
            # A plain selection leaves any separately-set `!room effort` intact
            # (the two knobs are orthogonal); an alias's own effort applies at
            # each task while the room sets none.
            db.set_room_model(conn, token, model, namespace=room_namespace)
            effort = db.get_room(conn, token).effort
        return _describe_room_default(model, effort) + moved

    if sub == "effort":
        level = rest.lower()
        if not level:
            return _room_effort_usage()
        if level == "default":
            db.set_room_effort(conn, token, None)
            return "Room effort reset."
        if level not in _EFFORT_LEVELS:
            return _room_effort_usage()
        db.set_room_effort(conn, token, level)
        return f"Room effort set to `{level}`."

    if sub == "host":
        return _room_host(conn, token, ctx.user_id)

    if sub == "guests":
        return _room_guests(conn, token, ctx.user_id, rest.lower())

    if sub == "speak":
        return _room_speak(conn, config, token, ctx.user_id, rest.lower())

    if sub == "disposition":
        return _room_disposition(conn, config, token, ctx.user_id, rest.lower())

    if sub == "group":
        return _room_group(conn, room, ctx.user_id, rest)

    if sub == "managed":
        return _room_managed(conn, config, room, ctx.user_id, rest.lower())

    if sub in ("share", "unshare"):
        return (
            "Room grants are gone: your turns here use everything you can reach, "
            "and your personal memory is not loaded into a shared room. Ask in "
            "your private room for anything the others should not read."
        )

    return (
        "Usage: `!room` (show), `!room model <alias>`, `!room effort <level>`, "
        "`!room provider [<id>|default]` (admin, native rooms), "
        "`!room host`, `!room guests <off|held|direct>`, "
        "`!room speak [mention|classifier|off|default]`, "
        "`!room disposition [reserved|friendly|default]`, "
        "`!room group [<id>|none]`, `!room managed [on|off]`, `!room notes [<room>]`, `!room deleted [on <n>]`. "
        "Use `default` to clear."
    )


def provider_default_model(config: Config, provider_id: str | None) -> str:
    """The model a native room on ``provider_id`` runs with no model pin:
    `[brain.native] model` (else the provider's own) on native's default
    provider, the provider's `default_model` on another listed one."""
    from .brain import native_providers
    from .brain._resolve import native_provider_id

    spec = native_providers(config.brain).get(provider_id or "")
    own = (getattr(spec, "default_model", "") or "").strip()
    if provider_id and provider_id == native_provider_id(config):
        return (config.brain.native.model or "").strip() or own
    return own


def _describe_room_provider(config: Config, conn, token: str, room, surface: str) -> str:
    """`!room`'s provider line, for a room whose brain is native; else ''."""
    from .brain._resolve import effective_provider

    kind = brain_for_room(config, conn, token, surface).kind
    if kind != "native":
        return ""
    stored = (getattr(room, "provider", None) or "").strip()
    running = effective_provider(config, kind, stored or None)
    if not stored:
        return f"Provider: `{running}` (native's default)."
    if stored != running:
        return (
            f"Provider: this room is set to `{stored}`, which `[brain.native] providers` "
            f"no longer lists; it is running `{running}`."
        )
    return f"Provider: `{stored}`."


def _room_provider_command(ctx: CommandContext, token: str, room, value: str) -> str:
    """`!room provider [<id>|default]`: which provider a native room runs on.

    Admin-only, because the provider decides which key is billed (D22), and
    offered only from `[brain.native] providers`. The room's model stays when
    it resolves within the new provider and is cleared otherwise; a switch
    that would leave the room with neither a model nor the provider's default
    model is refused.
    """
    from .brain._resolve import (
        ResolveError,
        effective_provider,
        native_provider_id,
        native_reach_ids,
        select_for_person,
        stored_provider,
    )

    config, conn = ctx.config, ctx.conn
    kind = brain_for_room(config, conn, token, ctx.surface).kind
    listed = native_reach_ids(config)
    wanted = value.strip()
    if not wanted:
        line = _describe_room_provider(config, conn, token, room, ctx.surface)
        if not line:
            return "Only a native room has a provider; this room runs the `anthropic` provider."
        offered = ", ".join(f"`{p}`" for p in listed)
        return f"{line}\nProviders: {offered}."
    if not config.is_admin(ctx.user_id):
        return "Only an admin can change this room's provider. `!room provider` shows it."
    refusal = room_policy.settings_refusal(conn, token, ctx.user_id)
    if refusal:
        return refusal
    if kind != "native":
        return "Only a native room has a provider. Set the room's brain first with `!brain native`."
    target = native_provider_id(config) if wanted.lower() == "default" else wanted
    if not target or target not in listed:
        offered = ", ".join(f"`{p}`" for p in listed) or "none"
        return f"`{wanted}` isn't one of native's providers. Providers: {offered}."
    current = effective_provider(config, kind, room.provider)
    if target == current and stored_provider(config, kind, target) == (room.provider or None):
        return f"This room already runs on `{target}`."
    keep_model = False
    if room.model:
        picked = select_for_person(
            room.model, config, kind=kind, provider=stored_provider(config, kind, target),
            is_admin=True,
        )
        keep_model = not isinstance(picked, ResolveError) and not picked.provider_changed
    if not keep_model and not provider_default_model(config, target):
        return (
            f"`{target}` has no default model, so this room would have nothing to run. "
            f"Set `[providers.{target}] default_model`, or set the provider and a model "
            "together in the room settings."
        )
    db.set_room_provider(conn, token, stored_provider(config, kind, target))
    lines = [f"Room provider set to `{target}`."]
    if room.model and not keep_model:
        db.set_room_model_effort(conn, token, None, None)
        lines.append(
            f"Its model default (`{room.model}`) was cleared — it is not a `{target}` model. "
            "Set a new one with `!room model <name>`."
        )
    return "\n".join(lines)


#: What `!room notes` says in a shared or incognito room, whatever was asked:
#: it shows nothing and does nothing else.
ROOM_NOTES_REFUSAL = "Use your private chat with me for your notes."


def _room_notes(ctx: CommandContext, room, query: str) -> str:
    """`!room notes [<name|n>]`: the user's own notes about a shared room (ISSUE-608).

    Read-only: writes go through the bot or the web pane. Refused in any room
    that is shared, incognito (the notes are the user's memory, ISSUE-1243),
    or not registered (nothing then says it is private). In a private room,
    a bare call lists the user's shared rooms
    plus any room they have notes for, numbered; a name, token or number shows
    that room's notes.
    """
    from istota import storage
    from istota.rooms.lookup import Ambiguous, Found, numbered_list, resolve_room

    conn, user_id = ctx.conn, ctx.user_id
    if room is None or _in_shared_room(ctx) or _in_incognito_room(ctx):
        return ROOM_NOTES_REFUSAL
    noted = storage.room_notes_tokens(ctx.config, user_id)
    match = resolve_room(conn, user_id, query, include_left_with_notes=noted,
                         by_number=True)
    if not query or not isinstance(match, Found):
        candidates = match.candidates
        if not candidates:
            return ("You are not in any shared room, and you have no notes about one. "
                    "Notes are kept per shared room; ask me to note something about a "
                    "room, or edit them from the room's menu in web chat.")
        if isinstance(match, Ambiguous):
            head = f"More than one room matches \"{query}\". Pick one by number:"
        elif query:
            head = f"No room of yours matches \"{query}\". Your rooms:"
        else:
            head = "Your shared rooms. `!room notes <name or number>` shows your notes:"
        return head + "\n" + numbered_list(candidates, mark_notes=True)
    found = match.candidate
    label = found.name or found.token
    notes = storage.read_room_notes(ctx.config, user_id, found.token)
    if not notes:
        return f"You have no notes about {label}."
    return f"**Your notes about {label}**\n\n{notes}"


def _room_deleted(ctx: CommandContext, room, args: str) -> str:
    """`!room deleted [on <n>]`: the email threads and WhatsApp groups the user
    deleted the room of while I was switched off there, and the way to switch
    one on again (#1381, #1403).

    Stands in for the `!<bot> on` a member sends in the room on the web, so it
    is refused wherever `!room notes` is: the list names subjects and
    correspondents.
    """
    from istota.confirmations import flatten
    from istota.rooms import veto as room_veto
    from istota.transport._types import ParticipantRef

    conn, user_id = ctx.conn, ctx.user_id
    if room is None or _in_shared_room(ctx) or _in_incognito_room(ctx):
        return "Use your private chat with me for the rooms you deleted."
    word = room_veto.command_word(ctx.config)

    def label(kept: dict) -> str:
        if kept["surface"] == "whatsapp":
            what = "A WhatsApp group"
        else:
            subject = flatten(kept["subject"] or "")
            what = f"Email thread: {subject}" if subject else (
                "An email thread whose subject I no longer have")
        return f"{what}, switched off {kept['at']} UTC"

    def waiting(kept: dict) -> str:
        # A guest of a group is kept as a digest, which says nothing to anyone.
        guests = [p for p in kept["waiting"] if not p.startswith("u:")]
        names = ["you" if person == f"u:{user_id}" else flatten(person.partition(":")[2])
                 for person in kept["waiting"]
                 if person not in guests or kept["surface"] != "whatsapp"]
        if guests and kept["surface"] == "whatsapp":
            names.append("a guest" if len(guests) == 1 else f"{len(guests)} guests")
        return ", ".join(names)

    rooms = room_veto.deleted_rooms(conn, user_id)
    if not rooms:
        return "No room you deleted has me switched off."
    words = args.split()
    if (len(words) == 2 and words[0].lower() == "on"
            and re.fullmatch(r"[0-9]{1,6}", words[1])
            and 1 <= int(words[1]) <= len(rooms)):
        kept = rooms[int(words[1]) - 1]
        in_group = kept["surface"] == "whatsapp"
        outcome = room_veto.apply(
            conn, ctx.config, room_token=kept["token"], verb=room_veto.ON,
            # From this private chat, whatever surface that is on.
            author=ParticipantRef(surface="web", surface_ref=user_id, user_id=user_id),
        )
        if outcome is not None and outcome.state == room_veto.ON:
            return (f"I'm back on. {label(kept)}. The next "
                    + ("message a member writes there" if in_group else "mail on it")
                    + " makes a new room.")
        left = next((r for r in room_veto.deleted_rooms(conn, user_id)
                     if r["token"] == kept["token"]), kept)
        how = (f"by sending `!{word} on` in the group" if in_group else
               f"by a mail on the thread with `!{word} on` as its first line")
        return (f"Noted. {label(kept)}. I stay off until these people agree, "
                f"each {how}: {waiting(left)}.")
    lines = ["Rooms you deleted while I was switched off there. "
             "`!room deleted on <number>` switches one on:"]
    for number, kept in enumerate(rooms, 1):
        who = waiting(kept)
        lines.append(f"{number}. {label(kept)}" + (f" by {who}" if who else ""))
    if any(kept["surface"] == "whatsapp" for kept in rooms):
        lines.append(f"A member can also send `!{word} on` in the WhatsApp group.")
    return "\n".join(lines)


def _room_host(conn, token: str, user_id: str) -> str:
    """`!room host`: claim a room that has lost its host (multiplayer D14)."""
    from istota.rooms import policy as room_policy

    outcome = room_policy.claim_host(conn, token, user_id)
    if outcome == "claimed":
        return "You are now this room's host. Guests' turns run on your behalf."
    if outcome == "already_host":
        return "You are this room's host."
    if outcome == "held_by_another":
        host = room_policy.seated_host(conn, token)
        return f"This room's host is {host}. A host is never replaced while present."
    if outcome == "group_managed":
        room = db.get_room(conn, token)
        what = ("room's membership follows" if db.is_group_owned_room(room)
                else "room is run by")
        return (
            f"This {what} group '{room.group_id}'. Only an owner of that group "
            "can host it."
        )
    if outcome == "number_on_hold":
        return "Your WhatsApp number is on hold, so you cannot host this group's room yet."
    return "Only a member of this room can host it."


def _room_group(conn, room, user_id: str, value: str) -> str:
    """`!room group [<id>|none]`: the group this room is linked to (Stage 27).

    Any member may read the link; setting it is the host's, to one of the
    host's own groups (`room_policy.group_link_refusal`, which the web PATCH
    asks too).
    """
    from istota.rooms import policy as room_policy

    value = value.strip()
    if not value:
        if not room.group_id:
            return (
                "This room is not linked to a group. `!room group <id>` links it, "
                "so members' turns here carry that group's memory."
            )
        return (
            f"This room is linked to group `{room.group_id}`. Its memory loads here "
            "only while everyone in the room is a member and no guest is present."
        )
    group_id = None if value.lower() == "none" else value
    refusal = room_policy.group_link_refusal(conn, room.token, user_id, group_id)
    if refusal:
        return refusal
    db.set_room_group(conn, room.token, group_id)
    if group_id is None:
        return "This room is no longer linked to a group."
    return (
        f"This room is linked to group `{group_id}`. Its memory loads here only "
        "while everyone in the room is a member and no guest is present."
    )


def _room_managed(conn, config, room, user_id: str, value: str) -> str:
    """`!room managed [on|off]`: hand this linked room to its group, or give it
    back. Any member may ask who runs it; who may change it is
    `groups.rooms.handover_refusal`'s question."""
    from istota.groups import room_notice
    from istota.groups import rooms as group_rooms
    from istota.groups.policy import GroupError
    from istota.rooms import policy as room_policy

    if not value:
        return _describe_who_runs(conn, room)
    if value not in ("on", "off"):
        return "Usage: `!room managed [on|off]`."
    step = group_rooms.hand_over_room if value == "on" else group_rooms.release_room
    try:
        outcome = step(conn, room.token, user_id)
    except GroupError as refused:
        return str(refused)
    group = room_notice.group_name(conn, room.group_id)
    if outcome == group_rooms.OFFERED:
        return f'Offered to the group "{group}". {_who_accepts(conn, room)}'
    if outcome == group_rooms.WITHDRAWN:
        return f'The offer to the group "{group}" is withdrawn.'
    if outcome == group_rooms.RELEASED:
        host = room_policy.seated_host(conn, room.token)
        if host is None:
            return (
                f'The group "{group}" no longer runs this room. It has no host now: a '
                "member takes over with `!room host`."
            )
        return (
            f'The group "{group}" no longer runs this room. Its host is {host}, who '
            "decides its settings. The room is still linked to the group."
        )
    text = (
        f'The group "{group}" now runs this room. Its owners here decide the settings, '
        "and one of them takes over if the host leaves."
    )
    gap = room_policy.audience_gap(conn, room.token, room.group_id)
    why = room_notice.audience_text(conn, config, room.group_id, gap) if gap else None
    return f"{text} {why}" if why else text


def _who_accepts(conn, room) -> str:
    from istota.groups import rooms as group_rooms

    how = _how_to_accept(conn, room)
    if group_rooms.owner_here(conn, room):
        return f"One of its owners in this room {how}."
    return f"None of its owners is in this room, so one has to join first, and then {how}."


def _how_to_accept(conn, room) -> str:
    """What the owner has to send. In a Talk conversation with several people a
    command counts only in a message that mentions the bot."""
    if db.get_room_binding(conn, room.token, "talk") is not None:
        return "accepts by mentioning me with `!room managed on`"
    return "accepts with `!room managed on`"


def _describe_who_runs(conn, room) -> str:
    from istota.groups import room_notice
    from istota.groups import rooms as group_rooms
    from istota.rooms import policy as room_policy

    if db.is_group_owned_room(room):
        group = room_notice.group_name(conn, room.group_id)
        return f'This room\'s membership follows the group "{group}", whose owners decide its settings.'
    host = room_policy.seated_host(conn, room.token)
    decides = (
        f"its host ({host}) decides its settings" if host
        else "nobody decides its settings until a member takes over with `!room host`"
    )
    if db.is_group_run_room(room):
        group = room_notice.group_name(conn, room.group_id)
        owners = ", ".join(group_rooms.governing_owners(conn, room))
        if owners:
            return (
                f'The group "{group}" runs this room. Its owners here decide the settings: '
                f"{owners}."
            )
        return f'The group "{group}" runs this room. None of its owners is here, so {decides}.'
    if not room.group_id or db.get_group(conn, room.group_id) is None:
        return f"This room is not linked to a group, so {decides}."
    group = room_notice.group_name(conn, room.group_id)
    if group_rooms.open_offer(conn, room):
        return f'{host} offered this room to the group "{group}". {_who_accepts(conn, room)}'
    return (
        f"No group runs this room, so {decides}. The host can offer it to the group "
        f'"{group}" with `!room managed on`.'
    )


def _room_guests(conn, token: str, user_id: str, value: str) -> str:
    """`!room guests <off|held|direct>`: how guests are answered. Host only."""
    from istota.rooms import policy as room_policy

    policy = room_policy.ensure_policy(conn, token)
    if policy is None:
        return "This room has no guest policy."
    if not value:
        return f"Guest replies here: `{policy.guest_reply}`."
    refusal = room_policy.guest_reply_refusal(conn, token, user_id)
    if refusal:
        return refusal
    if value not in room_policy.GUEST_REPLY_VALUES:
        return "Usage: `!room guests <off|held|direct>`."
    room_policy.set_guest_reply(conn, token, value)
    return f"Guest replies here are now `{value}`."


#: What each speech mode means, for `!room speak`'s replies.
_SPEECH_MODE_WORDS = {
    "mention": "only when addressed",
    "classifier": "when the conversation calls for it",
    "off": "on every turn",
}


def _room_speak(conn, config, token: str, user_id: str, value: str) -> str:
    """`!room speak [mention|classifier|off|default]`: when I answer an
    unaddressed turn here (ISSUE-640). Any member may read it; setting it is
    the host's, and an email thread room has no such setting."""
    from istota.rooms import policy as room_policy
    from istota.rooms import veto as room_veto

    if not value:
        mode, own = room_policy.speech_mode_source(
            conn, token, config.speech_gate.mode,
        )
        source = "this room" if own else "deployment default"
        return f"I speak here {_SPEECH_MODE_WORDS.get(mode, mode)}: `{mode}` ({source})."
    if value not in room_policy.SPEECH_MODE_VALUES:
        return "Usage: `!room speak [mention|classifier|off|default]`."
    refusal = room_policy.speech_mode_refusal(conn, token, user_id)
    if refusal:
        return refusal
    room_policy.set_speech_mode(conn, token, value)
    if value == room_policy.DEFAULT_SPEECH_MODE:
        mode = room_policy.effective_speech_mode(conn, token, config.speech_gate.mode)
        return f"This room now follows the deployment: `{mode}`."
    reply = f"I now speak here {_SPEECH_MODE_WORDS[value]} (`{value}`)."
    if value == "off":
        reply += (
            " That means I answer every message anyone sends in this room. To stop me "
            f"speaking here instead, use `!{room_veto.command_word(config)} off`."
        )
    return reply


#: What each disposition means, for `!room disposition`'s replies.
_DISPOSITION_WORDS = {
    "reserved": "only to a message addressed to me or asking me something",
    "friendly": "also to thanks or a remark about what I just said",
}


def _room_disposition(conn, config, token: str, user_id: str, value: str) -> str:
    """`!room disposition [reserved|friendly|default]`: how wide the classifier
    reads "for me" here (ISSUE-654). Any member may read it; setting it is the
    host's, under `speech_mode_refusal`, since it is part of when I speak."""
    from istota.rooms import policy as room_policy

    mode = room_policy.effective_speech_mode(conn, token, config.speech_gate.mode)
    mode = room_policy.normalize_mode(mode) or mode
    inert = ""
    if mode != "classifier":
        inert = (
            f" This room is on `{mode}`, so the setting does nothing until "
            "`!room speak classifier`."
        )
    if not value:
        disposition, own = room_policy.disposition_source(
            conn, token, config.speech_gate.disposition,
        )
        source = "this room" if own else "deployment default"
        return (
            f"When I judge whether to answer, I answer "
            f"{_DISPOSITION_WORDS[disposition]}: `{disposition}` ({source}).{inert}"
        )
    if value not in room_policy.DISPOSITION_VALUES:
        return "Usage: `!room disposition [reserved|friendly|default]`."
    refusal = room_policy.speech_mode_refusal(conn, token, user_id)
    if refusal:
        return refusal
    room_policy.set_disposition(conn, token, value)
    if value == room_policy.DEFAULT_DISPOSITION:
        disposition = room_policy.effective_disposition(
            conn, token, config.speech_gate.disposition,
        )
        return f"This room now follows the deployment: `{disposition}`.{inert}"
    return f"I now answer here {_DISPOSITION_WORDS[value]} (`{value}`).{inert}"


@command("status", "Show your running/pending tasks and system status", weak="checked")
async def cmd_status(ctx: CommandContext):
    config, conn, user_id = ctx.config, ctx.conn, ctx.user_id
    refusal = _private_only(ctx, "your tasks")
    if refusal is not None:
        return refusal
    rows = conn.execute(
        """
        SELECT id, status, prompt, created_at, source_type FROM tasks
        WHERE user_id = ? AND status IN ('pending', 'locked', 'running', 'pending_confirmation')
        AND incognito = 0
        ORDER BY created_at ASC
        """,
        (user_id,),
    ).fetchall()
    # A weak surface lists only this room's weak turns: the rest carry prompt
    # previews from the user's other rooms, held mail and jobs.
    if ctx.weak:
        rows = [r for r in rows if _weak_turn_here(ctx, db.get_task(conn, r["id"]))]

    interactive = [
        r for r in rows if r["source_type"] in PERSON_SOURCE_TYPES
    ]
    background = [
        r for r in rows if r["source_type"] not in PERSON_SOURCE_TYPES
    ]

    status_emoji = {
        "pending": "...",
        "locked": "[locked]",
        "running": "[running]",
        "pending_confirmation": "[confirm?]",
    }

    def _format_row(row):
        preview = row["prompt"][:60] + "..." if len(row["prompt"]) > 60 else row["prompt"]
        emoji = status_emoji.get(row["status"], "-")
        return f"- {emoji} #{row['id']} {preview}"

    lines = []
    if not rows:
        lines.append("No active or pending tasks.")
    else:
        if interactive:
            lines.append(f"**Your tasks ({len(interactive)}):**")
            lines.append("")
            for row in interactive:
                lines.append(_format_row(row))
        if background:
            if interactive:
                lines.append("")
            lines.append(f"**Background ({len(background)}):**")
            lines.append("")
            for row in background:
                tag = f"[{row['source_type']}] " if row["source_type"] != "scheduled" else "[scheduled] "
                preview = row["prompt"][:50] + "..." if len(row["prompt"]) > 50 else row["prompt"]
                emoji = status_emoji.get(row["status"], "-")
                lines.append(f"- {emoji} #{row['id']} {tag}{preview}")
        if not interactive and not background:
            lines.append("No active or pending tasks.")

    # `[confirm?]` used to be a dead end — the row said a task was waiting on
    # the user and nothing here said how to answer it (ISSUE-241).
    if any(r["status"] == "pending_confirmation" for r in rows):
        lines.append("")
        lines.append("Answer a `[confirm?]` with `!confirm <task-id>` or `!confirm <task-id> no`.")

    if config.is_admin(user_id):
        total_running = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status = 'running'"
        ).fetchone()[0]
        total_pending = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status = 'pending'"
        ).fetchone()[0]
        lines.append("")
        lines.append(f"**System:** {total_running} running, {total_pending} queued")

    return "\n".join(lines)


# =============================================================================
# !usage command
# =============================================================================

# The 20-character ASCII bar the removed `!usage` drew, kept as it was: it reads
# well in a chat client, needs no markup, and is the one thing the admin card
# cannot do as compactly.
_USAGE_BAR_WIDTH = 20

# A reading younger than this gets no age footer; past it, the reply says how
# old the number is. Note what this does *not* mean: the module's default cache
# TTL is 1800s and a warm cache is shared with the dashboard and the doctor
# sweep, so a reading the module considers perfectly current is routinely one to
# thirty minutes old and the footer is therefore common rather than exceptional.
# That is the intent — the alternative reading of "only when something is wrong"
# would leave an admin unable to tell a live percentage from a half-hour-old
# one, which is the pair that matters when deciding whether to start a long run.
# What the threshold buys is only that a reply rendered off a fetch this second
# does not carry a pointless "0s old".
_USAGE_FRESH_SECONDS = 60

# The `user_id` filter for a non-admin whose id is empty. `task_usage.user_id`
# is `TEXT NOT NULL` and every writer stamps a real id, so this matches nothing
# — which is the right answer for a caller we cannot attribute, and the opposite
# of what passing the empty string through would do.
_NO_SUCH_USER = "\x00"


@command("usage", "Show token usage, and plan limits on a subscription", weak="allowed")
async def cmd_usage(ctx: CommandContext):
    """Token and cost totals, plus the Claude Code plan windows for an admin.

    Deliberately the same report as `istota usage` (`cli.cmd_usage`) and the
    dashboard's Token usage card, with one section they do not have — which is
    why the handler shares a name with the CLI's rather than apologising for it.

    **Three sections, gated additively**, exactly as `cmd_status` above appends
    its `**System:**` block: everyone sees their own token totals, an admin sees
    the fleet's, the by-brain split and the plan. No `_ADMIN_ONLY` set, no
    `dispatch` gate, no `!help` filter and no catalogue filter — the command is
    useful to everyone and only its account-wide parts are withheld. A non-admin
    is told nothing about what is missing, the way `!status` simply omits its
    system line.

    **Section 3 is gated on whether a reading is available, not on
    `config.brain.kind`.** `source_type_overrides` and `[brain] fallback` between
    them make the configured brain a poor proxy for "does this deployment burn
    the subscription" — a `native` deployment with a `claude_code` fallback is
    the case that most needs the number, and a `claude_code` one with an override
    sending scheduled work elsewhere still burns it. A credential the endpoint
    answers for is direct evidence instead. With no reading the section is
    omitted silently; a chat reply is not where an unreachable diagnostic
    endpoint gets reported, and `runtime.subscription_usage` says so properly.

    This handler renders and nothing else. The credential, the request, the parse
    and the deployment-wide cache all live in `subscription_usage`, so `!usage`,
    the admin card and the doctor check share one reading and one parser — the
    restored command is not the one that was deleted, which carried its own HTTP
    call, its own token reader and its own formatter.
    """
    import asyncio

    config, user_id = ctx.config, ctx.user_id
    refusal = _private_only(ctx, "your usage")
    if refusal is not None:
        return refusal
    is_admin = config.is_admin(user_id)

    # Commit the caller's transaction before blocking, the same way `cmd_drafts`
    # does below and for the same reason. The Talk poller wraps its whole batch
    # in one transaction and hands `dispatch` that connection, already mid-write
    # (the message cache upsert, the room membership touch) by the time a
    # `!command` runs. Everything this handler then does is blocking and some of
    # it is a network round trip bounded by `subscription_usage_timeout_seconds`,
    # so leaving the poll's write lock held across it stalls every other writer
    # in the daemon — scheduler, workers, web — on their busy timeout, for a
    # command that only reads. Nothing here writes, so unlike the drafts case
    # there is no durability question, only the lock.
    if ctx.conn is not None:
        try:
            ctx.conn.commit()
        except sqlite3.Error:
            # A connection we could not commit is the caller's problem, not a
            # reason to refuse a read-only report.
            logger.debug("!usage could not commit the caller's transaction", exc_info=True)

    # Both halves block — SQLite queries, and on a cache miss an HTTPS GET — and
    # this coroutine runs on the loop that polls every Talk conversation. Hence
    # `to_thread`.
    lines = await asyncio.to_thread(_usage_token_sections, config, user_id, is_admin)

    if is_admin:
        # Imported here, not at module scope: `commands` is imported on the Talk
        # polling path and `subscription_usage` pulls in urllib and subprocess.
        from istota.usage import subscription as subscription_usage

        # One clock for the fetch, the cache freshness and the age footer.
        now = time.time()
        snapshot = await asyncio.to_thread(
            subscription_usage.get_snapshot, config, now_ts=now
        )
        # `ctx.conn` on the loop thread, where this runs — the resolver reads
        # the live profile row and should reuse the connection already open
        # rather than making its own.
        lines += _usage_plan_section(snapshot, config, user_id, now, ctx.conn)

    return "\n".join(lines)


def _usage_token_sections(config: Config, user_id: str, is_admin: bool) -> list[str]:
    """Sections 1 and 2, from `task_usage`. Blocking — call it in a thread.

    Opens its own connection rather than taking the handler's: this runs in a
    worker thread, and a sqlite3 connection refuses to be used from any thread
    but the one that made it, which in `dispatch` is the event loop's.
    `outbound_drafts.release` reaches the database from `!drafts` the same way.
    """
    # `db.iso_utc_days_ago`, not a local one: it sits beside
    # `db.sql_datetime_days_ago` precisely so a caller picks between the two
    # date formats by name. `' '` sorts below `'T'`, so the wrong one against
    # `task_usage.created_at` is silently wrong rather than an error.
    day_since = db.iso_utc_days_ago(1)
    month_since = db.iso_utc_days_ago(30)
    # A non-admin is filtered to their own rows and learns nothing about anyone
    # else's consumption; an admin gets the fleet. `None` is the *only* way to
    # ask for the fleet, so the non-admin branch must never produce a value
    # `db._usage_filters` would treat as absent — it gates on truthiness, and an
    # empty `user_id` would silently drop the WHERE clause and hand a member the
    # whole deployment's totals. No caller passes one today; this is one
    # expression rather than a promise about every future transport.
    scope = None if is_admin else (user_id or _NO_SUCH_USER)

    try:
        with db.get_db(config.db_path) as conn:
            day = db.usage_summary(conn, since=day_since, user_id=scope)
            month = db.usage_summary(conn, since=month_since, user_id=scope)
            brains = (
                db.usage_summary(conn, since=month_since, group_by="brain")
                if is_admin
                else []
            )
    except sqlite3.OperationalError as exc:
        # The table is named, and named with a word boundary. "no such table"
        # alone would catch a *different* missing table and report it as this
        # one — a real fault dressed up as a fresh deployment, with a remedy
        # that fixes nothing. A bare substring test is not enough either: the
        # child table `task_usage_models` contains this one's name, and `\b`
        # does not fire between `e` and `_`, which is exactly why it is here.
        if not re.search(r"no such table: task_usage\b", str(exc)):
            raise
        # A fresh deployment, not a fault. `db.get_db` only connects — it is
        # `init_db` that runs `schema.sql` — so the remedy names something that
        # actually creates the table rather than telling the reader to try again
        # and get the same line forever. `istota usage` says the same words.
        # Guarded because `dispatch` would otherwise put "no such table:
        # task_usage" into a chat room, and because section 3 is still worth
        # rendering underneath.
        return [
            "**Token usage**",
            "",
            "No usage data yet — the `task_usage` table is created when the "
            "database is initialized. Restart the daemon, or run `istota init`.",
        ]

    lines = [f"**Token usage** — {'fleet' if is_admin else user_id}", ""]
    if not day["rows"] and not month["rows"]:
        # Not a row of zeroes, which reads as a measured nothing. `istota usage`
        # declines the same way.
        lines.append("No usage recorded.")
    else:
        lines.append(f"- 24h: {_usage_totals_line(day)}")
        lines.append(f"- 30d: {_usage_totals_line(month)}")

    if brains:
        # The section that answers "which brain is spending", and the reason the
        # command needs no brain in its name.
        lines += ["", "**By brain** (30d)", ""]
        for group in brains:
            key = str(group.get("key") or "unknown")
            lines.append(
                f"- {key}: {_compact_tokens(group['total_tokens'])} tokens, "
                f"{render_cost(group['cost_by_basis'])}"
            )
    return lines


def _usage_totals_line(summary: dict) -> str:
    """One window's row count, tokens, cache hit rate and cost."""
    rows = summary["rows"]
    return (
        f"{fmt_int(rows)} row{'' if rows == 1 else 's'}, "
        f"{_compact_tokens(summary['total_tokens'])} tokens, "
        f"{summary['cache_hit_rate'] * 100:.0f}% cached, "
        f"{render_cost(summary['cost_by_basis'])}"
    )


def _compact_tokens(value) -> str:
    """`31.4M`, `1.2M`, `9,840`.

    Compact only past a million, where the separators stop helping: the CLI's
    table gives a fleet total 15 characters of its own, while a chat line carries
    four figures and has to stay one line. Below that the comma-grouped integer
    is both shorter and exact.
    """
    try:
        total = int(value or 0)
    except (TypeError, ValueError):
        return COST_PLACEHOLDER
    for unit, size in (("B", 1_000_000_000), ("M", 1_000_000)):
        if abs(total) >= size:
            return f"{total / size:.1f}{unit}"
    return f"{total:,}"


def _usage_plan_section(
    snapshot: "UsageSnapshot",
    config: Config,
    user_id: str,
    now_ts: float,
    conn: sqlite3.Connection | None = None,
) -> list[str]:
    """Section 3 — the plan windows — or nothing at all.

    Omitted silently when there is nothing to show. A *stale* reading is not
    nothing: an old real number outranks a blank, and the footer admits its age.

    The heading names the brain, which is the disambiguation a `!cc-` prefix
    would have bought without spending the command name on it (and `!cc-usage` is
    unspellable anyway — `parse_command`'s `\\w` excludes hyphens).
    """
    if not snapshot.has_data:
        return []

    zone, zone_is_fallback = _usage_timezone(config, user_id, conn)
    lines = ["", "**Claude Code subscription**", ""]
    for window in snapshot.windows:
        if window.reset_since_read:
            # Its percent is the window before the reset (ISSUE-1244), and its
            # reset stamp is in the past, so neither is worth a line.
            lines.append(f"- {window.label}: reset, not read since")
            continue
        # Sanitized once and read twice. Formatting `window.percent` directly
        # beside a defended bar would put the defence on one half of the line
        # only — a string percent survives `float()` and then raises on `:.0f`,
        # and a NaN draws an empty bar labelled `nan`.
        percent = _usage_percent(window.percent)
        lines.append(
            f"- {window.label}: [{_usage_bar(percent)}] "
            f"{percent:.0f}%{_usage_reset(window, zone, zone_is_fallback)}"
        )

    spend = snapshot.spend
    if spend is not None and spend.enabled:
        # Money the account has actually committed, reported in minor units with
        # an explicit currency — not a token count priced at list. That is why it
        # does not contradict the rule keeping a dollar figure off the lines
        # above on a subscription deployment.
        lines += [
            "",
            f"**Extra usage:** {_usage_money(spend.used_minor, spend)} / "
            f"{_usage_money(spend.limit_minor, spend)} ({spend.percent:.0f}%)",
        ]

    age = snapshot.age_seconds(now_ts)
    if snapshot.error or age > _USAGE_FRESH_SECONDS:
        # The error itself stays out of the reply: what went wrong belongs in
        # `runtime.subscription_usage`, and all a reader needs here is that the
        # number is not current.
        lines += ["", f"_Reading is {_usage_age(age)} old._"]
    return lines


def _usage_percent(value) -> float:
    """A finite percentage in [0, 100], whatever arrives.

    `subscription_usage._percent` already guarantees this for a live reading;
    the repeat is because the cache is a file on disk and this renders a
    fixed-width field, where a NaN or a string would produce a ragged bar or a
    `nan` label rather than a wrong number. `OverflowError` is caught explicitly:
    `round(inf)` raises it and it is neither a `TypeError` nor a `ValueError`.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN, which compares false against everything, 0 included
        return 0.0
    return min(100.0, max(0.0, number))


def _usage_bar(percent: float) -> str:
    """A 20-character bar, filled by floor rather than by rounding.

    Floor, and a full bar reserved for 100, because the two ends are what a
    quota display is read for: `round` fills all twenty blocks from 97.5% up, so
    a window with headroom left draws as one with none, and empties the bar
    below 2.5% so a window that is being consumed draws as untouched. Floor also
    makes the fill monotonic, where `round`'s banker's rule gives 12.5% two
    blocks and 17.5% four. A non-zero percentage always shows at least one block
    for the same reason: "some" must not render as "none".

    The spec's own sample output agrees on every value it shows — 40% is eight
    blocks, 21% is four, 0% is none.
    """
    if percent >= 100.0:
        return "#" * _USAGE_BAR_WIDTH
    filled = int(percent / 100.0 * _USAGE_BAR_WIDTH)
    if percent > 0.0:
        filled = max(1, filled)
    filled = min(_USAGE_BAR_WIDTH - 1, filled)
    return "#" * filled + "-" * (_USAGE_BAR_WIDTH - filled)


def _usage_reset(window: "UsageWindow", zone: tzinfo, zone_is_fallback: bool) -> str:
    """`" (resets Aug 22 18:07)"` in the reader's own clock, or nothing.

    Absolute, where the admin card's sub-line is relative: a chat reply is read
    once and possibly hours later, while the card re-renders every 60 seconds.
    Both derive from the one `resets_at`.
    """
    raw = window.resets_at
    if not raw:
        return ""
    try:
        text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        local = parsed.astimezone(zone)
        # Built field by field rather than with `%-d`, which is a glibc/BSD
        # extension rather than a portable strftime directive.
        stamp = f"{local:%b} {local.day} {local:%H:%M}"
    except (AttributeError, OverflowError, TypeError, ValueError):
        # The whole conversion is inside the guard, not just the parse, and
        # `OverflowError` is in the tuple for one specific reason: a date at the
        # edge of the range parses cleanly and then overflows on the shift into
        # the reader's zone. `9999-12-31T23:00:00Z` is *canonical* — it survives
        # `subscription_usage._normalize_resets_at` unchanged — and raises for a
        # reader east of UTC while rendering fine for one west of it, so which
        # admin typed `!usage` would decide whether the command worked. The
        # module has the same note for the same value, one keystroke from the
        # sentinel expiry this codebase writes into credential files.
        #
        # A reset stamp that cannot be rendered degrades to no stamp, exactly as
        # an unparseable one does. The percentage is still the reading, and
        # `dispatch` would otherwise post the raw exception to the room.
        return ""
    if zone_is_fallback:
        # Name the clock, because it is not the reader's own.
        stamp += " UTC"
    return f" (resets {stamp})"


def _usage_timezone(
    config: Config, user_id: str, conn: sqlite3.Connection | None = None
) -> tuple[tzinfo, bool]:
    """`(zone, say_utc)` for the invoking user.

    `Config.resolve_user_timezone`, not `config.get_user(...).timezone`, and the
    difference is user-visible: the resolver prefers the live `user_profiles`
    row over the in-memory `UserConfig` precisely so a web-UI timezone edit takes
    effect without a scheduler restart (ISSUE-099). Reading the in-memory config
    would render every reset stamp in the zone the daemon booted with, which is
    the staleness that issue exists to have fixed — and `cmd_export` below
    already resolves it the live way, so two commands in this file would
    disagree about what time it is for the same user.

    `conn` is threaded through for the reason the resolver's own signature gives:
    a caller already holding a framework-DB connection should not make it open
    another, which on the FUSE-backed mount is per-call FD churn.

    The resolver never returns empty and never validates — it hands back a
    string, and wrapping it in `ZoneInfo` is the caller's job, invalid names
    included. So the second element is not "did we find a profile" but the
    simpler and more honest "are these times UTC": true when the resolver landed
    on its own `"UTC"` fallback, when the user set UTC deliberately, and when the
    name does not parse. All three render a UTC clock, and the line's job is to
    say which zone it is showing rather than why that zone was picked.
    """
    from zoneinfo import ZoneInfo

    name = config.resolve_user_timezone(user_id, conn=conn)
    if name.strip().upper() != "UTC":
        try:
            return ZoneInfo(name), False
        except Exception:
            # A typo in a profile is not a reason to fail a reply.
            logger.debug("unusable timezone %r for %s in !usage", name, user_id)
    return timezone.utc, True


def _usage_money(minor: int, spend: "Spend") -> str:
    """A pay-as-you-go amount, in major units of its own currency.

    Both the divisor *and* the precision come from the payload's own `exponent`,
    never a hardcoded 100 — that is wrong for every currency that is not
    two-decimal, and it is the bug the removed implementation carried. Taking the
    precision from the same place is what keeps a zero-decimal currency from
    rendering `500.00`, which is two digits the account never had.

    Not routed through `usage_render.fmt_money`, and the distinction is the whole
    reason this line is allowed to carry a currency symbol at all: that rule
    formats a *token cost*, where a sub-cent figure has to stay visible rather
    than round to `$0.00`. This is a credit balance already quantized to its own
    smallest unit, so it is exact at `exponent` places and never sub-unit.
    """
    try:
        exponent = max(0, int(spend.exponent))
    except (AttributeError, TypeError, ValueError):
        exponent = 2
    try:
        major = float(minor) / (10**exponent)
    except (TypeError, ValueError):
        return COST_PLACEHOLDER
    text = f"{major:.{exponent}f}"
    # ISO 4217 codes are uppercase, but nothing upstream normalizes the field,
    # so a `"usd"` off the wire would otherwise render `1.25 usd`.
    currency = str(spend.currency or "USD").upper()
    return f"${text}" if currency == "USD" else f"{text} {currency}"


def _usage_age(seconds: float) -> str:
    """`45s`, `2m`, `1h 04m`, `6d 2h`. Two units at most.

    `doctor._duration` is the same six lines, and is not imported: `doctor` is
    reached from inside every `load_config`, while this module sits on the Talk
    polling path, so the dependency would run the wrong way for a formatter this
    small. The cost rule is shared because it carries a correctness rule; a
    coarse duration does not.
    """
    total = int(max(0.0, seconds))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


@command("memory", "Show memory: `!memory user`, `!memory channel`, `!memory facts`", weak="refused")
async def cmd_memory(ctx: CommandContext):
    config, conn = ctx.config, ctx.conn
    user_id, args = ctx.user_id, ctx.args
    target = args.strip().lower()

    # The room's own notes are read by everyone in it already; the user's
    # memory and facts are theirs alone.
    if target == "user" or target == "facts" or target.startswith("facts "):
        refusal = _private_only(ctx, "your memory")
        if refusal is not None:
            return refusal

    if target in ("user", "channel") and not config.has_workspace:
        return "No workspace is configured -- cannot read memory files."

    if target == "user":
        from .storage import read_user_memory_v2
        content = read_user_memory_v2(config, user_id)
        if content:
            return f"**User memory** ({len(content)} chars):\n\n{content}"
        return "**User memory:** (empty)"

    if target == "channel":
        from .storage import read_channel_memory
        content = read_channel_memory(config, _room_token(ctx))
        if content:
            return f"**Channel memory** ({len(content)} chars):\n\n{content}"
        return "**Channel memory:** (empty)"

    if target == "facts":
        try:
            from .memory.knowledge_graph import ensure_table, get_current_facts, format_facts_for_prompt
            ensure_table(conn)
            # Count the list this renders rather than asking a counter for the
            # same number — that split is what let the header disagree with the
            # body it labels (ISSUE-472).
            facts = get_current_facts(conn, user_id)
            total = len(facts)
            if total == 0:
                return "**Knowledge graph:** (no facts)"
            text = format_facts_for_prompt(facts)
            if total <= 20:
                return f"**Knowledge graph** ({total} facts):\n\n{text}"
            # Summarize by subject for large fact sets
            subjects: dict[str, int] = {}
            for f in facts:
                subjects[f.subject] = subjects.get(f.subject, 0) + 1
            summary = ", ".join(f"{s} ({n})" for s, n in sorted(subjects.items(), key=lambda x: -x[1]))
            return (
                f"**Knowledge graph** ({total} facts across {len(subjects)} entities):\n\n"
                f"**Entities:** {summary}\n\n"
                f"Use `istota-skill memory_search facts` or `!memory facts <entity>` to query specific entities."
            )
        except Exception as e:
            return f"Error reading knowledge graph: {e}"

    if target.startswith("facts "):
        entity = target[6:].strip()
        if not entity:
            return "Usage: `!memory facts <entity>`"
        try:
            from .memory.knowledge_graph import ensure_table, get_current_facts, format_facts_for_prompt
            ensure_table(conn)
            facts = get_current_facts(conn, user_id, subject=entity)
            if facts:
                text = format_facts_for_prompt(facts)
                return f"**Facts about {entity}** ({len(facts)}):\n\n{text}"
            return f"**Facts about {entity}:** (none found)"
        except Exception as e:
            return f"Error reading knowledge graph: {e}"

    return "Usage: `!memory user`, `!memory channel`, or `!memory facts`"


@command("cron", "List/enable/disable scheduled jobs: `!cron`, `!cron enable <name>`, `!cron disable <name>`", weak="checked")
async def cmd_cron(ctx: CommandContext):
    config, conn, user_id, args = ctx.config, ctx.conn, ctx.user_id, ctx.args
    from .cron_loader import set_job_enabled

    parts = args.strip().split(maxsplit=1)
    subcmd = parts[0].lower() if parts else ""
    job_name = parts[1].strip() if len(parts) > 1 else ""

    if not (subcmd == "disable" and job_name):
        # Only stopping a job. The listing shows job prompts.
        what = "Turning a scheduled job on" if subcmd == "enable" else "Listing your scheduled jobs"
        refusal = _weak_refusal(ctx, what)
        if refusal is not None:
            return refusal

    # The "db_only" note names every cause because the user cannot tell them
    # apart from here: no CRON.md at all, no such job in it, an entry that did not
    # load (ISSUE-917), or a refused write on the rclone mount (ISSUE-369). Where
    # there is a file, the next sync tick reads it unchanged and reverts the row.
    db_only_note = (
        " Note: CRON.md was not updated (no file, no such job in it, an entry in it "
        "that did not load, or the write was refused) — change is DB-only and may "
        "not persist. Fix or remove an entry that did not load, then try again."
    )

    if subcmd == "enable" and job_name:
        job = db.get_scheduled_job_by_name(conn, user_id, job_name)
        if not job:
            return f"No scheduled job named '{job_name}' found."
        outcome = set_job_enabled(config, conn, job, True, by=ctx.surface)
        if outcome == "module":
            return (
                f"Enabled module job '{job_name}' (failure count reset; "
                "any scheduler suspension lifted)."
            )
        if outcome == "file":
            return (
                f"Enabled scheduled job '{job_name}' (failure count reset; "
                "any scheduler suspension lifted)."
            )
        return f"Enabled scheduled job '{job_name}' (failure count reset).{db_only_note}"

    if subcmd == "disable" and job_name:
        job = db.get_scheduled_job_by_name(conn, user_id, job_name)
        if not job:
            return f"No scheduled job named '{job_name}' found."
        outcome = set_job_enabled(config, conn, job, False, by=ctx.surface)
        if outcome == "module":
            return f"Disabled module job '{job_name}'."
        if outcome == "file":
            return f"Disabled scheduled job '{job_name}'."
        return f"Disabled scheduled job '{job_name}'.{db_only_note}"

    # Default: list all jobs
    refusal = _private_only(ctx, "your scheduled jobs")
    if refusal is not None:
        return refusal
    jobs = db.get_user_scheduled_jobs(conn, user_id)
    if not jobs:
        return "No scheduled jobs configured."

    lines = [f"**Scheduled jobs ({len(jobs)}):**", ""]
    for job in jobs:
        # Three states, two columns. `DISABLED` wins over `SUSPENDED` when a
        # job is both: the user's own intent is the more informative of the
        # two, and it is the one they can act on from here.
        #
        # `disabled_at` renders alongside it where there is one, symmetrically
        # with the suspension below. Without it the column would be write-only
        # — the legacy rescue arm's `IS NULL` test would be its sole reader —
        # and a `_module.*` row is exactly where an operator needs to see which
        # of the two stopped a job, since only one of them is theirs to undo.
        # An unstamped row predates the column or was switched off some other
        # way, and stays a bare `DISABLED` rather than claiming an author.
        if not job.enabled:
            status = "DISABLED"
            if job.disabled_at:
                status += f" since {job.disabled_at[:16]}"
        elif job.file_error:
            status = "NOT RUNNING, its CRON.md entry has a mistake: see Settings, Scheduled jobs"
        elif job.auto_disabled_at:
            status = f"SUSPENDED since {job.auto_disabled_at[:16]}"
        else:
            status = "enabled"
        kind = " (cmd)" if job.command else ""
        line = f"- **{job.name}**{kind} `{job.cron_expression}`"
        if job.timezone:
            line += f" `tz: {job.timezone}`"
        line += f" [{status}]"
        if job.model:
            line += f" `model: {job.model}`"
        if job.effort:
            line += f" `effort: {job.effort}`"
        if job.brain:
            line += f" `brain: {job.brain}`"
        if job.last_run_at:
            line += f" (last: {job.last_run_at[:16]})"
        if job.consecutive_failures > 0:
            line += f" **{job.consecutive_failures} failures**"
        lines.append(line)

    return "\n".join(lines)


@command("skills", "List available skills and their triggers", weak="allowed")
async def cmd_skills(ctx: CommandContext):
    config, user_id, args = ctx.config, ctx.user_id, ctx.args
    from .skills._loader import (
        effective_disabled_skills,
        get_skill_availability,
        load_skill_index,
        permission_withheld_skills,
    )
    from .skills._types import is_plugin, plugin_label

    skills_dir = config.skills_dir
    bundled_dir = getattr(config, "bundled_skills_dir", None)
    index = load_skill_index(skills_dir, bundled_dir=bundled_dir)

    is_admin = config.is_admin(user_id)

    # Disabled = instance-wide + per-user + the capability gate (a skill whose
    # requires_capability isn't available, e.g. browse/devbox with the service
    # undeployed). Shared with the executor + skills CLI so all three agree.
    disabled = effective_disabled_skills(config, user_id, index)
    not_permitted = permission_withheld_skills(config, user_id, index)

    # Check for detail view: !skills <name>
    skill_arg = args.strip() if args else ""
    if skill_arg and skill_arg in index:
        return _format_skill_detail(index[skill_arg], skill_arg, disabled, not_permitted)

    available = []
    unavailable = []
    disabled_skills = []

    for name in sorted(index):
        meta = index[name]
        if (meta.admin_only and not is_admin) or name in not_permitted:
            continue

        if name in disabled:
            disabled_skills.append((name, meta))
            continue

        status, missing_dep = get_skill_availability(meta)
        if status == "unavailable":
            unavailable.append((name, meta, missing_dep))
        else:
            available.append((name, meta))

    lines = [f"**Skills** ({len(index)} total)", ""]
    for name, meta in available:
        tags = []
        if meta.always_include:
            tags.append("always")
        if meta.admin_only:
            tags.append("admin")
        if meta.keywords:
            tags.append(f"keywords: {', '.join(meta.keywords[:5])}")
        if meta.resource_types:
            tags.append(f"resources: {', '.join(meta.resource_types)}")
        if meta.source_types:
            tags.append(f"sources: {', '.join(meta.source_types)}")
        if is_plugin(meta):
            tags.append(f"plugin: {plugin_label(meta)}")
        tag_str = f" ({'; '.join(tags)})" if tags else ""
        lines.append(f"- **{name}**: {meta.description}{tag_str}")

    if unavailable:
        lines.append("")
        lines.append("**Unavailable** (install to enable):")
        for name, meta, missing_dep in unavailable:
            # A plugin's name is no extra of this project, so there is no install line to give.
            if is_plugin(meta):
                lines.append(f"- {name} — missing `{missing_dep}` (plugin: {plugin_label(meta)})")
            else:
                lines.append(f"- {name} — missing `{missing_dep}` (`uv sync --extra {name}`)")

    if disabled_skills:
        lines.append("")
        lines.append("**Disabled**:")
        for name, meta in disabled_skills:
            lines.append(f"- {name} — {meta.description}")

    return "\n".join(lines)


def _format_skill_detail(meta, name, disabled, not_permitted=frozenset()):
    """Format detailed view for a single skill."""
    from .skills._loader import get_skill_availability
    from .skills._types import is_plugin, plugin_label

    lines = [f"**{name}**: {meta.description}", ""]

    status, missing_dep = get_skill_availability(meta)
    if name in not_permitted:
        lines.append("Status: not available to you")
    elif name in disabled:
        lines.append("Status: disabled by config")
    elif status == "unavailable":
        lines.append(f"Status: unavailable (missing `{missing_dep}`)")
        if not is_plugin(meta):
            lines.append(f"Install: `uv sync --extra {name}`")
    else:
        lines.append("Status: available")
    if is_plugin(meta):
        lines.append(f"Plugin: {plugin_label(meta)}")

    if meta.always_include:
        lines.append("Selection: always included")
    else:
        triggers = []
        if meta.keywords:
            triggers.append(f"keywords: {', '.join(meta.keywords)}")
        if meta.resource_types:
            triggers.append(f"resource types: {', '.join(meta.resource_types)}")
        if meta.source_types:
            triggers.append(f"source types: {', '.join(meta.source_types)}")
        if meta.file_types:
            triggers.append(f"file types: {', '.join(meta.file_types)}")
        if triggers:
            lines.append(f"Triggers: {'; '.join(triggers)}")

    if meta.admin_only:
        lines.append("Access: admin only")
    if meta.requires_permission:
        lines.append(f"Access: needs the `{meta.requires_permission}` permission, which an admin gives")

    if meta.dependencies:
        lines.append(f"Dependencies: {', '.join(meta.dependencies)}")

    return "\n".join(lines)


# =============================================================================
# !export command
# =============================================================================

_EXPORT_META_RE = re.compile(
    r"^(?:<!--|#)\s*export:token=([^,]+),last_id=(\d+)"
    r"(?:,last_msg_id=(\d+))?,updated=([^\s>]+)"
)


def _parse_export_metadata(first_line: str) -> dict | None:
    """Parse metadata from the first line of an export file."""
    m = _EXPORT_META_RE.match(first_line.strip())
    if not m:
        return None
    meta = {
        "token": m.group(1),
        "last_id": int(m.group(2)),
        "updated": m.group(4),
    }
    if m.group(3) is not None:
        meta["last_msg_id"] = int(m.group(3))
    return meta


def _build_export_metadata(
    token: str, last_id: int, fmt: str, last_msg_id: int | None = None,
) -> str:
    """Build the metadata header line.

    ``last_id`` is the highest task id written, ``last_msg_id`` the highest
    `messages.id`, present when the history came from the `messages` store.
    """
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cursor = f"last_id={last_id}"
    if last_msg_id is not None:
        cursor += f",last_msg_id={last_msg_id}"
    if fmt == "markdown":
        return f"<!-- export:token={token},{cursor},updated={ts} -->"
    return f"# export:token={token},{cursor},updated={ts}"


def _max_message_id(messages) -> int | None:
    ids = [m.message_id for m in messages if m.message_id is not None]
    return max(ids) if ids else None


def _turns_after_cursor(messages, meta: dict) -> list:
    """The turns an incremental export has not written yet.

    The message-id cursor covers answered and unanswered turns alike. A file
    written before it existed, or history served from the `tasks` fallback,
    has only the task-id cursor, under which every unanswered turn reads as id
    0 and is skipped. A file carrying the old header gains the message cursor
    on its next append, so that gap is one append wide.
    """
    last_msg_id = meta.get("last_msg_id")
    if last_msg_id is not None and all(m.message_id is not None for m in messages):
        return [m for m in messages if m.message_id > last_msg_id]
    return [m for m in messages if m.id > meta["last_id"]]


# Upper bound on turns pulled for an export. A conversation rarely approaches
# this; it just keeps a runaway room from materializing unbounded history.
_EXPORT_LIMIT = 10000


def _format_db_timestamp(created_at: str, tz=None) -> str:
    """Format a DB ISO ``created_at`` string to a readable local time."""
    if not created_at:
        return ""
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if tz:
            dt = dt.astimezone(tz)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return created_at[:16]


def _export_note_label(note: "db.SteerNote") -> str:
    return "note while it worked" if note.read else "note while it worked, not read"


def _format_history_markdown(
    messages: list["db.ConversationMessage"], bot_name: str, tz=None,
) -> str:
    """Render completed conversation turns (user prompt + bot result) as
    markdown. Surface-agnostic — works for any conversation_token."""
    lines: list[str] = []
    for m in messages:
        ts = _format_db_timestamp(m.created_at, tz)
        if m.prompt and m.prompt.strip():
            lines.append("")
            # External sender first, as `context._speaker_label` has it: a room
            # guest's or a correspondent's turn carries no user of its own, and
            # the row's user would otherwise name the account it reached.
            speaker = getattr(m, "external_sender", None) or m.user_id or "User"
            lines.append(f"**{speaker}** — {ts}")
            lines.append(m.prompt.strip())
        for note in m.steer_notes:
            lines.append("")
            lines.append(
                f"**{note.user_id or 'User'}** ({_export_note_label(note)})"
                f" — {_format_db_timestamp(note.created_at, tz)}"
            )
            lines.append(note.text.strip())
        for answer, closing in closed_answers(m):
            lines.append("")
            lines.append(f"**{bot_name}** ({closing}) — {ts}")
            lines.append(answer.strip())
        if m.result and m.result.strip():
            lines.append("")
            lines.append(f"**{bot_name}** — {ts}")
            lines.append(m.result.strip())
        lines.append("")
        lines.append("---")
    return "\n".join(lines)


def _format_history_text(
    messages: list["db.ConversationMessage"], bot_name: str, tz=None,
) -> str:
    """Render completed conversation turns as plaintext."""
    lines: list[str] = []
    for m in messages:
        ts = _format_db_timestamp(m.created_at, tz)
        if m.prompt and m.prompt.strip():
            lines.append(f"{m.user_id or 'User'} — {ts}")
            lines.append(m.prompt.strip())
            lines.append("")
        for note in m.steer_notes:
            lines.append(
                f"{note.user_id or 'User'} ({_export_note_label(note)})"
                f" — {_format_db_timestamp(note.created_at, tz)}"
            )
            lines.append(note.text.strip())
            lines.append("")
        for answer, closing in closed_answers(m):
            lines.append(f"{bot_name} ({closing}) — {ts}")
            lines.append(answer.strip())
            lines.append("")
        if m.result and m.result.strip():
            lines.append(f"{bot_name} — {ts}")
            lines.append(m.result.strip())
            lines.append("")
    return "\n".join(lines).rstrip()


def _export_display_path(user_id: str, parts: list[str], export_path: Path) -> str:
    return "/" + "/".join(["Users", user_id, *parts, export_path.name])


def _write_export(user_root: Path, parts: list[str], name: str, content: str) -> bool:
    from .storage import write_regular_file

    try:
        return _export_file_op(
            user_root, parts,
            lambda fd: write_regular_file(Path(name), content, dir_fd=fd),
        )
    except (OSError, ValueError) as e:
        logger.warning("export_dir_refused error=%s", e)
        return False


def _export_file_op(user_root: Path, parts: list[str], op):
    """Run ``op(dir_fd)`` on the export folder, opened afresh with no link followed.

    Each read and write walks from the user root again rather than reusing a
    path checked earlier, so a component swapped for a link in between fails
    the walk instead of redirecting the write (ISSUE-723).
    """
    from .workspace.writes import open_or_create_dirs

    fd = open_or_create_dirs(user_root, parts)
    try:
        return op(fd)
    finally:
        os.close(fd)


@command("export", "Export conversation history to a file: `!export [markdown|text]`", weak="refused")
async def cmd_export(ctx: CommandContext):
    config, conn = ctx.config, ctx.conn
    user_id, conversation_token, args = ctx.user_id, _room_token(ctx), ctx.args
    mount = config.workspace_path
    if mount is None:
        return "No workspace is configured — cannot write export file."

    # Parse format
    fmt_arg = args.strip().lower()
    if fmt_arg in ("text", "txt", "plaintext"):
        fmt = "text"
        ext = ".txt"
    else:
        fmt = "markdown"
        ext = ".md"

    # Build export path. The user's tree is bound read-write into their tasks,
    # so the directories are opened without following a link and the file is
    # read and replaced through the leaf-guarded helpers.
    from .storage import read_regular_file, validate_conversation_token
    from .workspace.writes import open_or_create_dirs

    validate_conversation_token(conversation_token)
    user_root = config.workspace_root(user_id) if user_id else None
    export_parts = [config.bot_dir_name, "exports", "conversations"]
    try:
        if user_root is None:
            raise OSError("no user root")
        os.close(open_or_create_dirs(user_root, export_parts))
    except (OSError, ValueError) as e:
        logger.warning("export_dir_refused user=%s error=%s", user_id, e)
        return "Could not write the export file: its folder is not a plain folder."
    export_path = user_root.joinpath(*export_parts, f"{conversation_token}{ext}")

    # Resolve user timezone — live DB value so it tracks travel (ISSUE-099).
    from zoneinfo import ZoneInfo

    tz_str = config.resolve_user_timezone(user_id)
    try:
        tz = ZoneInfo(tz_str)
    except Exception:
        tz = None

    bot_name = config.bot_name

    # Conversation history comes from the tasks DB (each completed task is a
    # user prompt + bot result turn), so export works on any surface — Talk,
    # web chat, future ones — without reaching into a surface's message store.
    messages = db.turns_as_the_room_shows(
        conn, conversation_token,
        db.get_conversation_history(
            conn, conversation_token, limit=_EXPORT_LIMIT,
            retention_days=config.scheduler.task_retention_days,
        ),
        viewer=user_id,
    )
    format_md = fmt == "markdown"
    render = _format_history_markdown if format_md else _format_history_text

    # Check for existing export
    try:
        existing_content, refusal = _export_file_op(
            user_root, export_parts,
            lambda fd: read_regular_file(Path(export_path.name), dir_fd=fd),
        )
    except (OSError, ValueError) as e:
        logger.warning("export_dir_refused user=%s error=%s", user_id, e)
        return "Could not write the export file: its folder is not a plain folder."
    if refusal is not None:
        logger.warning("export_read_refused user=%s reason=%s", user_id, refusal)
        return "Could not read the existing export file; it was left unchanged."
    existing_meta = None
    if existing_content:
        existing_meta = _parse_export_metadata(existing_content.split("\n", 1)[0])

    if existing_meta and existing_meta["token"] == conversation_token:
        # Incremental export — only turns newer than the stored cursor.
        new_messages = _turns_after_cursor(messages, existing_meta)
        if not new_messages:
            return "No new messages since last export."

        last_id = max(existing_meta["last_id"], *(m.id for m in new_messages))
        # A batch served from the `tasks` fallback carries no message ids, so
        # the message cursor is dropped rather than kept stale: carried
        # forward, the next `messages`-path append would rewrite this batch.
        last_msg_id = _max_message_id(new_messages)
        new_content = render(new_messages, bot_name, tz=tz)

        # Replace first line (metadata) with the updated one, then append.
        rest = existing_content.split("\n", 1)[1] if "\n" in existing_content else ""
        new_meta = _build_export_metadata(
            conversation_token, last_id, fmt, last_msg_id,
        )
        if not _write_export(
            user_root, export_parts, export_path.name,
            new_meta + "\n" + rest.rstrip("\n") + "\n" + new_content + "\n",
        ):
            return "Could not write the export file."

        rel_path = _export_display_path(user_id, export_parts, export_path)
        return f"Appended {len(new_messages)} new messages to `{rel_path}`"

    # Full export
    if not messages:
        return "No messages to export."

    # Not `messages[-1].id`: an unanswered turn carries id 0, and the
    # incremental export keys on the highest task id already written.
    last_id = max(m.id for m in messages)
    title =await resolve_room_name(ctx, conversation_token)

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    if tz:
        now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M")

    meta_line = _build_export_metadata(
        conversation_token, last_id, fmt, _max_message_id(messages),
    )

    if format_md:
        header_parts = [meta_line, "", f"# {title}", "", f"**Exported:** {now_str}", "", "---"]
    else:
        header_parts = [meta_line, "", title, f"Exported: {now_str}", "=" * 40]

    body = render(messages, bot_name, tz=tz)
    content = "\n".join(header_parts) + "\n" + body + "\n"
    if not _write_export(user_root, export_parts, export_path.name, content):
        return "Could not write the export file."

    rel_path = _export_display_path(user_id, export_parts, export_path)
    return f"Exported {len(messages)} messages to `{rel_path}`"


@command("more", "Show execution trace for a task: `!more #31875` or `!more 31875`", weak="checked")
async def cmd_more(ctx: CommandContext):
    from . import confirmations

    config, conn, user_id, args = ctx.config, ctx.conn, ctx.user_id, ctx.args
    task_id = parse_task_id(args)
    if task_id is None:
        return "Usage: `!more #<task_id>` — show the execution trace for a completed task."

    task = db.get_task(conn, task_id)
    if not task:
        return f"Task #{task_id} not found."

    # Only allow viewing your own tasks (unless admin)
    if task.user_id != user_id and not config.is_admin(user_id):
        return f"Task #{task_id} belongs to another user."
    if ctx.weak and not _weak_turn_here(ctx, task):
        return _weak_refusal(ctx, "Showing a task from another room or a scheduled job")

    refusal = _task_refusal(ctx, task) or _left_group_room_refusal(conn, user_id, task)
    if refusal is not None:
        return refusal

    raw_trace = task.execution_trace
    if raw_trace and (task.user_id != user_id or _in_shared_room(ctx)):
        raw_trace = confirmations.trace_for_others(raw_trace)

    if not task.execution_trace:
        if task.status in ("pending", "locked", "running"):
            return f"Task #{task_id} is still {task.status} — trace available after completion."
        return f"Task #{task_id} has no execution trace (pre-trace task or non-streaming execution)."

    try:
        trace = json.loads(raw_trace)
    except (json.JSONDecodeError, TypeError):
        return f"Task #{task_id} has a corrupted execution trace."

    # Format the trace
    prompt_preview = task.prompt[:80] + "..." if len(task.prompt) > 80 else task.prompt
    lines = [
        f"**Task #{task_id}** ({task.status}) — {prompt_preview}",
        "",
    ]

    for entry in trace:
        if entry.get("type") == "tool":
            lines.append(f"🔧 {entry['text']}")
        elif entry.get("type") == "text":
            # Indent assistant text to distinguish from tool calls
            text = entry["text"].strip()
            if text:
                lines.append(f"> {text}")
        elif entry.get("type") == "steer":
            lines.append(f"↪️ Your note: {entry['text']}")
        elif entry.get("type") == "gate":
            # The question a parked attempt asked (ISSUE-592).
            answered = " (approved)" if entry.get("outcome") == "approved" else ""
            lines.append(f"❓ {(entry.get('text') or '').strip()}{answered}")

    # Add result summary
    if task.result:
        result_preview = task.result[:200] + "..." if len(task.result) > 200 else task.result
        lines.append("")
        lines.append(f"**Result:** {result_preview}")
    elif task.error:
        error_preview = task.error[:200] + "..." if len(task.error) > 200 else task.error
        lines.append("")
        lines.append(f"**Error:** {error_preview}")

    return "\n".join(lines)


# =============================================================================
# !retry / !resume — user-initiated re-run of a failed/cancelled task
# =============================================================================

# Interactive source types eligible for a user-initiated retry. A retry is a
# fresh conversational turn in the same room, so only room-scoped interactive
# tasks qualify. No weak surface is in it, so `!retry` and `!resume` are refused
# there (#1383): a copy keeps the original's source type, and re-running a task
# of a strong surface from SMS would start a turn at that surface's reach.
_RETRYABLE_SOURCE_TYPES = ("talk", "email", "repl", "web", "whatsapp")

# Automated occurrences of a job the user defined. Re-running one queues a fresh
# occurrence of the job's *current* definition rather than cloning the failed
# row (ISSUE-632), so a job fixed after the failure runs the fixed version.
_RUN_NOW_SOURCE_TYPES = ("scheduled", "briefing")


def retry_refusal(config, user_id: str, task: "db.Task") -> str | None:
    """Why ``user_id`` may not re-run ``task``, else None.

    The one rule behind `!retry`, `!resume`, the web chat's Retry button and the
    bell's Run-now action, so the four cannot disagree. Any failed or cancelled
    task qualifies whatever its attempt count or failure reason: a task that
    exhausted its automatic retries is the commonest case (ISSUE-631).
    """
    if task.user_id != user_id and not config.is_admin(user_id):
        return f"Task #{task.id} belongs to another user."
    if task.source_type not in (*_RETRYABLE_SOURCE_TYPES, *_RUN_NOW_SOURCE_TYPES):
        return (
            f"Task #{task.id} is a `{task.source_type}` task, which can't be "
            "re-run this way."
        )
    if task.status in ("running", "locked", "pending"):
        return (
            f"Task #{task.id} is still {task.status} — use `!stop` first if "
            "you want to restart it."
        )
    if task.status == "pending_confirmation":
        return (
            f"Task #{task.id} is awaiting your confirmation — reply normally "
            "to answer it."
        )
    if task.status == "completed":
        return f"Task #{task.id} completed successfully — there's nothing to retry."
    if task.status not in ("failed", "cancelled"):
        return f"Task #{task.id} is {task.status} and can't be retried."
    return None


def _author_left_room(conn, room_token: str, user_id: str) -> bool:
    """Whether ``user_id`` is out of the room, not only out of its web list.

    A present participant row decides first: removing a WhatsApp group in web
    chat deletes the member row while the person is still in the conversation,
    and a Talk departure keeps it until the next fresh roster. A dismissal
    without a member row is a hide from before hiding kept the membership.
    """
    rows, present = conn.execute(
        "SELECT COUNT(*), COUNT(*) FILTER (WHERE left_at IS NULL) "
        "FROM room_participants WHERE room_token = ? AND user_id = ? "
        "AND kind = 'principal'",
        (room_token, user_id),
    ).fetchone()
    if rows:
        return present == 0
    return not (db.is_room_member(conn, room_token, user_id)
                or db.is_room_dismissed(conn, room_token, user_id))


def _rerun_room_refusal(conn, user_id: str, task: "db.Task") -> str | None:
    """Why a copy of ``task`` may not answer into its room any more, else None.

    A task id reaches from any room and the copy answers where the original was
    asked, so a former member could post into a group they left, and an answer
    to a room that is switched off would be dropped once it was written.
    """
    from istota.rooms.veto import is_vetoed
    from istota.transport.routing import is_whatsapp_group_room

    if not task.conversation_token:
        return None
    room = db.get_room(conn, db._canonical_room_token(conn, task.conversation_token))
    if room is None:
        return None
    if _author_left_room(conn, room.token, task.user_id):
        who = "you are" if task.user_id == user_id else "its author is"
        return f"Task #{task.id} is in a room {who} no longer in."
    if is_vetoed(conn, room.token):
        return f"Task #{task.id} is in a room where I am switched off."
    if room.archived and is_whatsapp_group_room(conn, room.token):
        return f"Task #{task.id} is in a WhatsApp group that is archived, so its answer can't be sent."
    return None


async def _resolve_retry_target(ctx: CommandContext) -> "tuple[db.Task | None, str]":
    """Resolve the failed/cancelled task a `!retry`/`!resume` targets.

    Returns ``(task, error)``: on success ``task`` is a ``db.Task`` and
    ``error`` is ``""``; on failure ``task`` is ``None`` and ``error`` is a
    user-facing message. Mirrors ``!more``/``!steer``: an explicit ``#<id>`` if
    given, else the most recent failed/cancelled interactive task in the
    resolved canonical room. Own-task only, unless admin. A scheduled job or a
    briefing is reached by its ``#<id>`` only.
    """
    config, conn, user_id, args = ctx.config, ctx.conn, ctx.user_id, ctx.args
    room_token = db.resolve_room_token(conn, ctx.surface, ctx.conversation_token) \
        or ctx.conversation_token

    id_str = args.strip()
    if id_str:
        target_id = parse_task_id(id_str)
        if target_id is None:
            return None, (
                "Usage: `!retry [#<task_id>]` — re-run a failed or cancelled "
                "task (defaults to the last one in this room)."
            )
        task = db.get_task(conn, target_id)
        if task is None:
            return None, f"Task #{target_id} not found."
        if task.user_id != user_id and not config.is_admin(user_id):
            return None, f"Task #{task.id} belongs to another user."
        # The reply quotes the task's prompt.
        refusal = _task_refusal(ctx, task)
        if refusal is not None:
            return None, refusal
        refusal = retry_refusal(config, user_id, task)
        if refusal is not None:
            return None, refusal
        return task, ""

    placeholders = ",".join("?" * len(_RETRYABLE_SOURCE_TYPES))
    row = conn.execute(
        f"""
        SELECT id FROM tasks
        WHERE user_id = ? AND conversation_token = ?
          AND source_type IN ({placeholders})
          AND status IN ('failed', 'cancelled')
          AND {db.within_retention_sql()}
        ORDER BY created_at DESC LIMIT 1
        """,
        (user_id, room_token, *_RETRYABLE_SOURCE_TYPES, config.scheduler.task_retention_days),
    ).fetchone()
    if row is None:
        return None, "No failed or cancelled task in this room to retry."
    task = db.get_task(conn, row["id"])
    if task is None:
        return None, "No failed or cancelled task in this room to retry."
    refusal = _task_refusal(ctx, task)
    if refusal is not None:
        return None, refusal
    return task, ""


def _create_retry_task(
    conn, original: "db.Task", prompt: str, *, keeper_answer: str | None = None,
) -> int:
    """Create a fresh task copying the retry-relevant fields off ``original``.

    A new row (not a ``set_task_pending_retry`` flip of the old one) keeps the
    retry out of the automatic backoff / ``attempt_count`` pressure, leaves the
    failed attempt intact in history with its trace, and shows up as a fresh
    turn. ``parent_task_id`` keeps the lineage queryable. Delivery-relevant
    fields (``output_target`` / ``talk_delivery_token`` / ``model`` / ``effort``
    / ``skill``) are copied so the retry lands on the same surface as the
    original. ``brain`` is copied for the neighbouring reason: the retry re-runs
    the original attempt, so it runs the brain that attempt ran even if the room
    has since been pointed at another one, and ``provider`` with it.

    ``guest_participant_id`` and ``audience`` go with it (multiplayer D2/D3,
    the audience by `rooms.policy.follow_on_audience`):
    the prompt is a guest's fenced words, and without the guest a retry would
    run them as the host's own turn, at the host's grants. ``host_absent`` too,
    so a retried pass-on still passes on rather than replying. ``declinable``
    is not copied: a retry is somebody asking the bot again, so it answers.
    ``keeper_answer`` makes the copy pass on what a keeper said
    (`mail.note_answers.pass_on`), which always owes them a note.
    """
    from istota.rooms.policy import follow_on_audience

    keeper_answer = keeper_answer or original.keeper_answer

    return db.create_task(
        conn,
        prompt=prompt,
        user_id=original.user_id,
        source_type=original.source_type,
        conversation_token=original.conversation_token,
        parent_task_id=original.id,
        is_group_chat=original.is_group_chat,
        guest_participant_id=original.guest_participant_id,
        audience=follow_on_audience(conn, original),
        host_absent=original.host_absent or keeper_answer is not None,
        keeper_answer=keeper_answer,
        output_target=original.output_target,
        talk_delivery_token=original.talk_delivery_token,
        model=original.model,
        effort=original.effort,
        brain=original.brain,
        provider=original.provider,
        model_namespace=original.model_namespace,
        skill=original.skill,
        skill_args=original.skill_args,
        priority=original.priority,
    )


def _record_retry_user_turn(
    conn, task_id: int, original: "db.Task", surface: str,
) -> None:
    """Best-effort: store the retry's user turn in the room transcript.

    Body is the *original* clean prompt (never a `!resume` trace injection), so
    the retry reads as the user re-asking the question and future LLM context
    sees what was actually asked. ``task_id`` is the new task's id so the row
    pairs with the eventual assistant turn (``_store_room_turn``). Room surfaces
    only; mirrors `!steer`'s transcript write."""
    # The ownership question, and the conversion is behaviour-preserving for
    # every surface including email.
    #
    # **The asymmetry it cements is deliberate-for-now and unexamined**, and is
    # recorded here so whoever asks finds it from the code: an email `!confirm`
    # records its exchange (`_record_confirm_exchange` gates on
    # `_TRANSCRIPT_SURFACES`, member plus guest) while an email `!retry` records
    # no user turn at all. Both are `role='user'` rows in the same room, and the
    # two gates disagree about email. Which of them is right is a product
    # question nobody has put; naming this one for ownership does not settle it.
    if not is_room_member(surface):
        return
    token = original.conversation_token
    if not token:
        return
    try:
        if db.get_room(conn, token) is not None:
            db.add_message(
                conn, token, role="user", body=original.prompt,
                origin_surface=surface, task_id=task_id,
                # The retry re-asks the original question, so it is the original
                # asker's turn — not the reader's, in a shared room. A guest's
                # turn is the guest's, never the host's the task runs as.
                author_user_id=(
                    None if original.guest_participant_id is not None
                    else original.user_id
                ),
                author_participant_id=original.guest_participant_id,
            )
    except Exception:
        logger.debug("retry transcript user-row write failed", exc_info=True)


def _render_prior_progress(task: "db.Task") -> str | None:
    """Render a failed task's execution trace as a prior-progress block for
    `!resume` injection, or ``None`` when there's no usable trace.

    Uses the verbatim Bash invocation (`raw`, per ISSUE-174) when present so the
    model sees the real command it ran, falling back to the tool description.
    Returns ``None`` for an absent/empty/corrupt trace so the caller degrades to
    `!retry` semantics (ISSUE-183: pre-trace failed tasks have no trace)."""
    if not task.execution_trace:
        return None
    try:
        trace = json.loads(task.execution_trace)
    except (json.JSONDecodeError, TypeError):
        return None
    lines: list[str] = []
    for entry in trace:
        etype = entry.get("type")
        if etype == "tool":
            raw = entry.get("raw")
            desc = (entry.get("text") or "").strip()
            if raw:
                lines.append(f"- ran: {raw}")
            elif desc:
                lines.append(f"- {desc}")
        elif etype == "text":
            text = (entry.get("text") or "").strip()
            if text:
                lines.append(f"- (was thinking) {text}")
        elif etype == "steer":
            lines.append(f"- (the user added while you worked) {entry['text']}")
    if not lines:
        return None
    return "\n".join(lines)


def _build_resume_prompt(original_prompt: str, progress: str) -> str:
    """Prepend the prior-progress block to the original prompt for `!resume`.

    Injecting into the stored prompt (rather than a dedicated executor context
    section) keeps the change to the command layer — it flows through every
    brain and context path unchanged."""
    return (
        "You were previously working on the task below and got part of the way "
        "through before the attempt ended. Here's what you already did — "
        "continue from where you left off, and don't repeat these steps unless "
        "you actually need a result again:\n\n"
        f"{progress}\n\n"
        "--- Original request ---\n\n"
        f"{original_prompt}"
    )


@dataclass(frozen=True)
class RetryOutcome:
    """A re-run that was queued: the new task and the line that reports it."""

    new_task_id: int
    message: str
    # True when the re-run is a fresh occurrence of a scheduled job or briefing
    # rather than a copy of the failed task.
    run_now: bool = False


def _run_job_now(conn, config, task: "db.Task", resume: bool) -> "RetryOutcome | str":
    """Re-run a failed scheduled job or briefing occurrence as a fresh one."""
    from istota import scheduler

    if task.source_type == "briefing":
        if not task.briefing_name:
            return f"Task #{task.id} doesn't name its briefing, so it can't be re-run."
        new_id, refusal = scheduler.run_briefing_now(
            conn, config, task.user_id, task.briefing_name,
            parent_task_id=task.id,
        )
        label = f"briefing '{task.briefing_name}'"
    else:
        job = (
            db.get_scheduled_job(conn, task.scheduled_job_id)
            if task.scheduled_job_id else None
        )
        if job is None or job.user_id != task.user_id:
            return (
                f"Task #{task.id} isn't linked to a scheduled job that still "
                "exists, so there's nothing to re-run."
            )
        new_id, refusal = scheduler.run_scheduled_job_now(
            conn, config, job, parent_task_id=task.id,
        )
        label = f"job '{job.name}'"
    if new_id is None:
        return refusal
    # A run-now starts from the job's current definition, so there is no prior
    # progress to continue: the definition may have changed since.
    note = " from the start" if resume else ""
    return RetryOutcome(
        new_task_id=new_id,
        message=f"Running {label} now{note} as #{new_id} (re-run of #{task.id}).",
        run_now=True,
    )


def retry_task(
    conn, config, user_id: str, task: "db.Task", *,
    resume: bool = False, surface: str | None = None,
) -> "RetryOutcome | str":
    """Queue a re-run of ``task`` for ``user_id``, or return the refusal.

    The shared path behind `!retry`, `!resume`, `POST /chat/tasks/{id}/retry`
    and the bell's Run-now action. An interactive task is re-run as a copy
    (``resume`` prepends its prior progress); a scheduled job or briefing runs
    its current definition. ``surface`` is where the re-run was asked from, for
    the room transcript; ``None`` records nothing. The caller commits.
    """
    refusal = retry_refusal(config, user_id, task) or _left_group_room_refusal(conn, user_id, task)
    if refusal is not None:
        return refusal
    if task.source_type in _RUN_NOW_SOURCE_TYPES:
        return _run_job_now(conn, config, task, resume)
    refusal = _rerun_room_refusal(conn, user_id, task)
    if refusal is not None:
        return refusal

    preview = task.prompt[:80] + "..." if len(task.prompt) > 80 else task.prompt
    progress = _render_prior_progress(task) if resume else None
    if progress is None:
        new_id = _create_retry_task(conn, task, task.prompt)
        if resume:
            # No captured trace to continue from — degrade to a clean re-run.
            message = (
                f"No prior progress was captured for task #{task.id}, so I'm "
                f"retrying it from scratch as #{new_id}."
            )
        else:
            message = f"Retrying task #{task.id} as #{new_id}: {preview}"
    else:
        new_id = _create_retry_task(conn, task, _build_resume_prompt(task.prompt, progress))
        step_count = progress.count("\n") + 1
        message = (
            f"Resuming task #{task.id} as #{new_id}, continuing from {step_count} "
            f"prior step(s): {preview}"
        )
    if surface:
        _record_retry_user_turn(conn, new_id, task, surface)
    return RetryOutcome(new_task_id=new_id, message=message)


async def _retry_command(ctx: CommandContext, *, resume: bool) -> str:
    task, error = await _resolve_retry_target(ctx)
    if task is None:
        return error
    outcome = retry_task(
        ctx.conn, ctx.config, ctx.user_id, task,
        resume=resume, surface=ctx.surface,
    )
    if isinstance(outcome, str):
        return outcome
    ctx.conn.commit()
    return outcome.message


@command(
    "retry",
    "Re-run a failed/cancelled task from scratch: `!retry` (last in room) or "
    "`!retry #<id>`, which also runs a failed scheduled job or briefing again",
    weak="refused",
)
async def cmd_retry(ctx: CommandContext):
    return await _retry_command(ctx, resume=False)


@command(
    "resume",
    "Re-run a failed/cancelled task, continuing from its prior progress: "
    "`!resume` or `!resume #<id>`",
    weak="refused",
)
async def cmd_resume(ctx: CommandContext):
    return await _retry_command(ctx, resume=True)


# =============================================================================
# !search command
# =============================================================================


def _summarize_chunk(content: str) -> str:
    """Extract a 1-2 sentence summary from a memory search chunk."""
    lines = []
    for line in content.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        for prefix in ("User: ", "Bot: ", "user: ", "bot: "):
            if stripped.startswith(prefix):
                stripped = stripped[len(prefix):]
                break
        lines.append(stripped)

    text = " ".join(lines)
    if len(text) <= 200:
        return text
    for i in range(200, 80, -1):
        if text[i] in ".!?":
            return text[: i + 1]
    return text[:200] + "..."


# Personal / channel memory source types — not room-bound conversation turns.
# `skill_overlay` is here because it is the only surface that can answer "why
# does the bot always do X" for a rule that lives in one skill's overlay: the
# rule reaches a prompt only on a task that selected that skill, so a user
# searching for it from a room would otherwise get nothing.
_MEMORY_SOURCE_TYPES = (
    "memory_file", "user_memory", "skill_overlay",
    "channel_memory", "channel_memory_durable",
)
# The full default search set: room conversation turns + every memory kind.
_DEFAULT_SEARCH_SOURCE_TYPES = ["conversation", *_MEMORY_SOURCE_TYPES]
# Channel-scoped memory (belongs to the current room we fetched channel:{token} for).
_CHANNEL_MEMORY_SOURCE_TYPES = ("channel_memory", "channel_memory_durable")


def _search_memory(
    config: Config,
    conn: sqlite3.Connection,
    user_id: str,
    query: str,
    *,
    limit: int = 20,
    source_types: list[str] | None = None,
    since: str | None = None,
    conversation_token: str | None = None,
    match_mode: str = "and",
    allow_or_fallback: bool = False,
    prefix: bool = False,
) -> list[dict]:
    """Search the memory index and classify each hit onto a scope axis.

    Mirrors the two correct search callers (executor recall + the memory_search
    skill CLI): when ``conversation_token`` is set, the ``channel:{token}``
    namespace is searched too, and the default source set covers conversation
    turns plus every memory kind.

    Each result is classified independent of task-row existence:
      - ``conversation`` rows are room-bound — room token from the task row, or
        the durable ``messages`` store when the task row has aged out; else
        room-unknown (``conversation_token=None``, shown only under ``--all``).
      - ``channel_memory`` / ``channel_memory_durable`` rows belong to the
        current channel (we only fetched ``channel:{current}``): tagged with the
        current room token and ``is_memory=True``.
      - ``memory_file`` / ``user_memory`` / ``skill_overlay`` rows are the user's
        personal memory — not room-bound, ``is_memory=True``, room token ``None``.

    ``search()`` has already collapsed results carrying identical text
    (ISSUE-471); on top of that these are deduped by ``task_id``
    (conversation) and ``(source_type, source_id)`` (memory), keeping the
    higher-ranked hit.
    """
    if source_types is None:
        source_types = list(_DEFAULT_SEARCH_SOURCE_TYPES)

    include_user_ids = [f"channel:{conversation_token}"] if conversation_token else None

    try:
        results = memory_search_mod.search(
            conn, user_id, query, limit=limit,
            source_types=source_types,
            since=since,
            include_user_ids=include_user_ids,
            match_mode=match_mode,
            allow_or_fallback=allow_or_fallback,
            prefix=prefix,
        )
    except Exception as e:
        logger.debug("Memory search failed: %s", e)
        return []
    results = db.drop_unshown_turns(conn, conversation_token, results, viewer=user_id)

    out: list[dict] = []
    seen_conv: set[int] = set()
    seen_mem: set[tuple[str, str]] = set()

    for r in results:
        is_memory = r.source_type in _MEMORY_SOURCE_TYPES
        entry: dict = {
            "summary": _summarize_chunk(r.content),
            "source_type": r.source_type,
            "source_id": r.source_id,
            "is_memory": is_memory,
            "task_id": None,
            "talk_message_id": None,
            "conversation_token": None,
            "date": "",
            "room": "",
        }

        if r.source_type == "conversation":
            task_id_str = r.metadata.get("task_id") or r.source_id
            try:
                task_id = int(task_id_str)
            except (ValueError, TypeError):
                task_id = None

            room_token: str | None = None
            if task_id is not None:
                if task_id in seen_conv:
                    continue  # keep the higher-ranked chunk for this turn
                seen_conv.add(task_id)
                task = db.get_task(conn, task_id)
                if task:
                    room_token = task.conversation_token
                    entry["talk_message_id"] = task.talk_message_id
                    created = task.created_at or ""
                    entry["date"] = created[:10] if len(created) >= 10 else created
                else:
                    # Task row aged out of retention — recover room scope from
                    # the durable messages store so the hit isn't dropped.
                    try:
                        room_token = db.get_message_room_for_task(conn, task_id)
                    except Exception:
                        room_token = None
            entry["task_id"] = task_id
            entry["conversation_token"] = room_token
            entry["room"] = room_token or ""

        elif r.source_type in _CHANNEL_MEMORY_SOURCE_TYPES:
            key = (r.source_type, str(r.source_id))
            if key in seen_mem:
                continue
            seen_mem.add(key)
            entry["conversation_token"] = conversation_token
            entry["room"] = conversation_token or ""

        else:  # memory_file / user_memory / skill_overlay — personal, not room-bound
            key = (r.source_type, str(r.source_id))
            if key in seen_mem:
                continue
            seen_mem.add(key)

        out.append(entry)

    return out


async def _search_talk_api(
    config: Config,
    query: str,
    limit: int = 20,
) -> list[dict]:
    """Search Nextcloud Talk messages via the unified search API.

    Shares its implementation with ``nextcloud talk search`` so one call site
    serves both the user-facing command and the agent. Best-effort: a Talk
    hiccup must not wedge ``!search``.
    """
    from .async_runtime import get_talk_client

    try:
        data = await get_talk_client(config).search_messages(query, limit=limit)
    except Exception as e:
        logger.debug("Talk message search failed: %s", e)
        return []

    if not data:
        return []

    entries = data.get("entries", [])
    if not entries:
        return []

    base_url = config.nextcloud.url.rstrip("/")
    out = []
    for entry in entries:
        attrs = entry.get("attributes", {})
        token = attrs.get("conversation", "")
        message_id = attrs.get("messageId", "")
        title = entry.get("title", "")
        subline = entry.get("subline", "")

        talk_link = f"{base_url}/call/{token}#message_{message_id}"

        # subline has the message content; title is "username in roomname"
        out.append({
            "date": "",
            "room": token,
            "summary": subline or title,
            "talk_link": talk_link,
            "conversation_token": token,
            "talk_ref": token,
            "talk_hit_id": message_id,
        })

    return out


def _talk_hit_text(conn, hit: dict, user_id: str) -> str:
    """A Talk hit's preview as a model may read it.

    The reply is a post in the room, so a later task reads it as history.
    """
    from istota.rooms.private_replies import is_note_of_another, text_for_model

    reference = db.talk_message_reference(conn, hit.get("talk_ref") or "", hit.get("talk_hit_id"))
    if is_note_of_another(conn, reference, user_id):
        return "a note about a mail; open the message to read it"
    return text_for_model(hit["summary"], reference)


def _talk_hit_visible(conn, user_id: str, here: str | None, token: str | None) -> bool:
    """Whether a Talk search hit may be shown to `user_id`.

    The Talk search runs as the bot, so it answers from every conversation the
    bot is in, other users' private rooms included. A hit stays only in the
    room the command was sent from or a room the user is a current member of,
    and never from a room the bot is switched off in (#1366).
    """
    from istota.rooms.scopes import talk_conversation_readable
    from istota.rooms.veto import is_vetoed_ref

    try:
        return (
            talk_conversation_readable(conn, user_id, token or "", here=here)
            and not is_vetoed_ref(conn, "talk", token or "")
        )
    except Exception:  # noqa: BLE001 - fail toward hiding
        logger.debug("membership read failed for a Talk search hit", exc_info=True)
        return False


_ROOM_OFF_NOTE = (
    "The bot is switched off in that room, so its Talk messages were not "
    "searched. Only what was recorded before the switch can be found."
)


def _switched_off_note(conn, user_id: str, scope: str | None) -> str:
    """What a `!search` on Talk leaves out because the bot is switched off there."""
    from istota.rooms.scopes import is_current_member
    from istota.rooms.veto import is_vetoed, switched_off_talk_rooms

    if scope is None:
        return ""
    if scope != "all":
        off = is_vetoed(conn, scope) and is_current_member(conn, scope, user_id)
        return _ROOM_OFF_NOTE if off else ""
    count = len(switched_off_talk_rooms(conn, user_id))
    if not count:
        return ""
    rooms = "1 of your rooms" if count == 1 else f"{count} of your rooms"
    return f"The bot is switched off in {rooms}. Talk messages there were not searched."


@dataclass
class SearchArgs:
    scope: str | None  # None=current room, "all", or a conversation token
    query: str
    since: str | None = None  # "YYYY-MM-DD HH:MM:SS", or a date from --week
    memories_only: bool = False
    bad_since: str | None = None  # a --since value that is not a date


def _parse_search_args(args_str: str) -> SearchArgs:
    """Parse search arguments into SearchArgs.

    Flags (order-independent, combinable):
        --all               Search all rooms
        --room <token>      Search specific room
        --since YYYY-MM-DD  Only results on or after date
        --week              Shorthand for --since 7 days ago
        --memories          Only search memory files (not conversations)
    """
    parts = args_str.strip().split()
    if not parts:
        return SearchArgs(scope=None, query="")

    scope: str | None = None
    since: str | None = None
    bad_since: str | None = None
    memories_only = False
    query_parts: list[str] = []

    i = 0
    while i < len(parts):
        token = parts[i]
        if token == "--all":
            scope = "all"
        elif token == "--room" and i + 1 < len(parts):
            i += 1
            scope = parts[i].lstrip("#")
        elif token == "--since" and i + 1 < len(parts):
            i += 1
            since = stored_utc_bound(parts[i])
            if since is None:
                bad_since = parts[i]
        elif token == "--week":
            since = (date.today() - timedelta(days=7)).isoformat()
        elif token == "--memories":
            memories_only = True
        else:
            query_parts.append(token)
        i += 1

    query = " ".join(query_parts)

    # If no actual query was found (only flags with no value), treat the whole
    # input as query text so backward compat is preserved for edge cases
    if not query and not any(p.startswith("--") for p in parts if p in ("--all", "--week", "--memories")) and since is None:
        query = args_str.strip()

    return SearchArgs(
        scope=scope, query=query, since=since, memories_only=memories_only,
        bad_since=bad_since,
    )


async def _resolve_room_names(
    ctx: CommandContext,
    tokens: set[str],
) -> dict[str, str]:
    """Resolve conversation tokens to display names, surface-agnostically.
    Returns token→name map."""
    names: dict[str, str] = {}
    for token in tokens:
        names[token] = await resolve_room_name(ctx, token)
    return names


def _build_message_link(config: Config, token: str, message_id: int, conn=None) -> str | None:
    """Build a Nextcloud Talk deep link using the bound native address."""
    with db.get_db_if_present(config.db_path, conn) as c:
        binding = db.get_room_binding(c, token, "talk") if c is not None else None
    if binding:
        token = binding.surface_ref
    elif db.is_canonical_room_token(token):
        return None
    base_url = config.nextcloud.url.rstrip("/")
    return f"{base_url}/call/{token}#message_{message_id}"


def _format_search_results(results: list[dict], query: str) -> str:
    """Format search results for Talk output."""
    count = len(results)
    noun = "result" if count == 1 else "results"
    lines = [f"**{count} {noun}** for \"{query}\"", ""]

    for i, r in enumerate(results, 1):
        date = r.get("date", "")
        room_name = r.get("room_name", r.get("room", ""))
        summary = r.get("summary", "")

        location_parts = []
        if date:
            location_parts.append(f"**{date}**")
        if room_name:
            location_parts.append(f"in {room_name}")
        location = " ".join(location_parts)

        if location:
            lines.append(f"{i}. {location} — {summary}")
        else:
            lines.append(f"{i}. {summary}")

        if r.get("talk_link"):
            lines.append(f"   → {r['talk_link']}")
        elif r.get("task_id"):
            lines.append(f"   → task #{r['task_id']}")

        lines.append("")

    return "\n".join(lines).rstrip()


def _build_search_data(
    config: Config, query: str, results: list[dict], text: str, conn=None,
) -> dict:
    """Build the structured `search_results` payload for rich stream surfaces.

    Maps each enriched result dict onto the surface-neutral card shape the web
    client renders. A conversation card carries the `task_id` the client jumps
    to; a `talk_link` is included only when a `talk_message_id` is present (the
    Talk deep-link ceiling). `text` is the plain-text fallback (the transcript's
    durable record, and what a non-structured client shows)."""
    out: list[dict] = []
    for r in results:
        room_token = r.get("conversation_token")
        talk_message_id = r.get("talk_message_id")
        talk_link = r.get("talk_link")
        if not talk_link and room_token and talk_message_id:
            talk_link = _build_message_link(config, room_token, talk_message_id, conn)
        room_name = r.get("room_name") or None
        out.append({
            "source_type": r.get("source_type"),
            "summary": r.get("summary", ""),
            "date": r.get("date", ""),
            "room_token": room_token,
            "room_name": room_name,
            "task_id": r.get("task_id"),
            "talk_message_id": talk_message_id,
            "talk_link": talk_link,
        })
    return {"kind": "search_results", "query": query, "results": out, "text": text}


@command("search", "Search conversation history: `!search <query>`, `!search --all <query>`, `!search --since DATE <query>`, `!search --memories <query>`", weak="refused")
async def cmd_search(ctx: CommandContext):
    config, conn = ctx.config, ctx.conn
    user_id, conversation_token, args = ctx.user_id, _room_token(ctx), ctx.args
    # Results include the user's memories and, with `--all`, their other rooms.
    refusal = _private_only(ctx, "search results")
    if refusal is not None:
        return refusal
    parsed = _parse_search_args(args)
    if parsed.bad_since is not None:
        return f"`--since {parsed.bad_since}` is not a date. Use `--since YYYY-MM-DD`."
    if not parsed.query:
        return (
            "Usage: `!search <query>`, `!search --all <query>`, "
            "`!search --room <token> <query>`\n"
            "Filters: `--since YYYY-MM-DD`, `--week`, `--memories`"
        )

    source_types = list(_MEMORY_SOURCE_TYPES) if parsed.memories_only else None

    # The Nextcloud Talk full-text search is a Talk-only enhancement layered on
    # top of the memory index; skip it on other surfaces and for memories-only.
    if parsed.memories_only or ctx.surface != "talk":
        talk_results: list[dict] = []
    else:
        talk_results = await _search_talk_api(config, parsed.query)

    # Talk search returns native addresses; memory stores canonical identities.
    for result in talk_results:
        token = result.get("conversation_token")
        if token:
            result["conversation_token"] = db.resolve_room_token(conn, "talk", token) or token
    talk_results = [
        r for r in talk_results
        if _talk_hit_visible(conn, user_id, conversation_token, r.get("conversation_token"))
    ]
    for r in talk_results:
        r["summary"] = _talk_hit_text(conn, r, user_id)
    scope = parsed.scope
    if scope and scope != "all":
        scope = db.resolve_room_token(conn, ctx.surface, scope) or db._canonical_room_token(conn, scope)

    off_note = ""
    if ctx.surface == "talk" and not parsed.memories_only:
        off_note = _switched_off_note(conn, user_id, scope)

    def _assemble(mem_results: list[dict]) -> list[dict]:
        """Merge memory + Talk hits, apply the --since / room-scope filters, cap.
        Memory results take priority for task-id dedup."""
        seen_task_ids: set[int] = set()
        merged: list[dict] = []
        for r in mem_results:
            tid = r.get("task_id")
            if tid:
                seen_task_ids.add(tid)
            merged.append(r)
        for r in talk_results:
            tid = r.get("task_id")
            if tid and tid in seen_task_ids:
                continue
            merged.append(r)

        if parsed.since and talk_results:
            # A hit's date is a day, so compare on the bound's day.
            since_day = parsed.since[:10]
            merged = [r for r in merged if not r.get("date") or r["date"] >= since_day]

        # Apply room scoping. Only the conversation/Talk axis is room-bound;
        # memory rows (personal + current-channel memory) are never discarded in
        # the current-room view, and are excluded from a specific-room search
        # (they belong to the current room / the user, not the named room).
        if scope is None:
            merged = [
                r for r in merged
                if r.get("is_memory") or r.get("conversation_token") == conversation_token
            ]
        elif scope != "all":
            merged = [
                r for r in merged
                if not r.get("is_memory") and r.get("conversation_token") == scope
            ]
        return merged[:8]

    # The memory index is the surface-agnostic backbone. Pass the current room so
    # the channel namespace + channel-memory source types are searched, with
    # prefix matching for forgiveness. Run strict AND first (precision); if the
    # *scoped* result is empty, retry once in OR mode. The forgiveness gate has
    # to key on the scoped emptiness — a strict AND match in another room (found
    # via the user namespace) would otherwise suppress the OR retry even though
    # it never survives the scope filter, silently defeating forgiveness.
    def _run(match_mode: str) -> list[dict]:
        return _search_memory(
            config, conn, user_id, parsed.query,
            source_types=source_types, since=parsed.since,
            conversation_token=conversation_token,
            match_mode=match_mode, prefix=True,
        )

    all_results = _assemble(_run("and"))
    if not all_results:
        all_results = _assemble(_run("or"))

    if not all_results:
        # The plain-text message is the durable record; the empty structured
        # card lets a rich stream client render "no results" in place.
        text = f"No results for \"{parsed.query}\"."
        if off_note:
            text = f"{text} {off_note}"
        ctx.result_data = _build_search_data(config, parsed.query, [], text, conn)
        return text

    # Resolve room display names for all unique tokens
    tokens = {r["conversation_token"] for r in all_results if r.get("conversation_token")}
    room_names = await _resolve_room_names(ctx, tokens)

    # Enrich results with room names and (Talk-only) message links
    for r in all_results:
        token = r.get("conversation_token", "")
        r["room_name"] = room_names.get(token, token)

        # Deep links are a Talk concept — only build them on the Talk surface.
        msg_id = r.get("talk_message_id")
        if ctx.surface == "talk" and token and msg_id:
            r["talk_link"] = _build_message_link(config, token, msg_id, conn)

    text = _format_search_results(all_results, parsed.query)
    if off_note:
        text = f"{text}\n\n{off_note}"
    ctx.result_data = _build_search_data(config, parsed.query, all_results, text, conn)
    return text


@command(
    "trust",
    "Trust an email sender both ways — their mail is processed without asking, "
    "and you may be mailed at that address without approving each message: "
    "`!trust sender@example.com`",
    weak="refused",
)
async def cmd_trust(ctx: CommandContext):
    from istota.mail import sender_flags

    config, conn, user_id, args = ctx.config, ctx.conn, ctx.user_id, ctx.args
    if not args.strip():
        refusal = _private_only(ctx, "your trusted senders")
        if refusal is not None:
            return refusal
        db_senders = db.list_trusted_senders(conn, user_id)
        user_config = config.users.get(user_id)
        config_patterns = user_config.trusted_email_senders if user_config else []

        # One list, two meanings. Since the outbound approval gate shipped,
        # every entry here also authorizes *mailing* that address without
        # per-message approval — and every row written before it was made under
        # the narrower inbound-only meaning. Saying so is the price of not
        # carrying two lists; see `outbound_policy`'s module docstring.
        lines = ["**Trusted email senders** (inbound and outbound):", ""]
        if config_patterns:
            for p in sorted(config_patterns):
                lines.append(f"- `{p}` (config)")
        if db_senders:
            for s in db_senders:
                stored = s["sender_email"]
                # A row `!trust` stored as typed before ISSUE-1247 matches no mail.
                note = ("" if sender_flags.typed_address(stored) == stored
                        else " (matches no mail: `!untrust` it and trust the bare address)")
                lines.append(f"- `{stored}`{note}")
        if not config_patterns and not db_senders:
            lines.append("No trusted senders configured.")
        lines.append("")
        lines.append(
            "Mail from these is processed without asking, and mail *to* them "
            "is sent without waiting for your approval."
        )
        return "\n".join(lines)

    # Stored and matched exactly, so only one bare address may be stored
    # (ISSUE-1247): `Name <addr>` or `addr.` would be reported trusted and
    # match nobody.
    email = sender_flags.typed_address(args)
    if email is None:
        return "Usage: `!trust sender@example.com` or `!trust` to list."

    added = db.add_trusted_sender(conn, user_id, email)
    if added:
        return (
            f"Trusted `{email}` — their mail is processed without asking, and "
            "mail to that address is sent without waiting for your approval. "
            "`!untrust` reverses both."
        )
    return f"`{email}` is already trusted, for both incoming and outgoing mail."


def _visible_recipients(draft, *, t: Callable[..., str] | None = None) -> str:
    """To + Cc by address, Bcc by count.

    `!drafts` is refused in a shared room (ISSUE-609), but a private room's
    transcript can still be forwarded or exported, and printing the blind-carbon
    list would defeat the one property Bcc has. The count is enough for the
    user to recognise their own message.

    ``t`` renders a registry template, ``(template_id, **values) -> str``, in
    the reader's language; None is English, which `!drafts` keeps.
    """
    if t is None:
        from istota.i18n import render

        t = functools.partial(render.render, None, "en")
    shown = [*draft.to_addrs, *draft.cc_addrs]
    text = ", ".join(shown) or t("draft.recipients.none")
    if draft.bcc_addrs:
        text += " " + t("draft.recipients.bcc", count=len(draft.bcc_addrs))
    return text


def _draft_line(draft) -> str:
    """One held draft, addressable by id.

    Recipients and subject, and nothing of the body: the listing exists so the
    user can pick which draft to answer, and a body inlined here would push the
    others off a phone screen.
    """
    subject = (draft.subject or "(no subject)").replace("\n", " ")
    line = f"- `#{draft.id}` → {_visible_recipients(draft)} — {subject}"
    if draft.from_line:
        line += f" (from {draft.from_line})"
    return line


def _drafts_listing(drafts_list, *, lead: str) -> str:
    lines = [lead, ""]
    lines.extend(_draft_line(d) for d in drafts_list)
    lines.append("")
    lines.append("Answer with `!drafts send <id>` or `!drafts discard <id>`.")
    return "\n".join(lines)


@command(
    "drafts",
    "Outbound mail waiting for your approval: `!drafts`, `!drafts send <id>`, "
    "`!drafts discard <id>`",
    weak="checked",
)
async def cmd_drafts(ctx: CommandContext):
    """List and answer the outbound emails the approval gate held.

    Here so the gate is answerable from Talk, without a web session. The
    resolution rules deliberately mirror `!confirm` — bare verb acts only when
    exactly one draft is pending, several means say which — but the *tiebreak
    reasoning* is the opposite one, and worth stating so nobody "fixes" it into
    symmetry: an ambiguous `!confirm` resolves away from approval because it
    gates untrusted *inbound* mail, whereas an unambiguous `!drafts send` is the
    user releasing their own words. Ambiguity still refuses in both.
    """
    import asyncio

    from istota.mail import drafts

    # Each line names a held message's recipients and subject, from any room.
    refusal = _private_only(ctx, "your held mail")
    if refusal is not None:
        return refusal

    conn, user_id = ctx.conn, ctx.user_id
    parsed = parse_drafts_words(ctx.args)
    if isinstance(parsed, str):
        return parsed
    verb, target_id = parsed
    if verb != "discard":
        what = "Sending held mail" if verb == "send" else "Listing held mail"
        refusal = _weak_refusal(ctx, what)
        if refusal is not None:
            return refusal

    pending = drafts.pending_for_user(conn, user_id)
    if not pending:
        return "No outbound mail is waiting for your approval."
    if ctx.weak:
        # Discard only, and naming no recipient or subject on a plaintext channel.
        return _weak_drafts_discard(ctx, pending, target_id)

    if verb in ("", "list"):
        if target_id is not None:
            # A bare `!drafts 41` names a draft but no decision. Refuse rather
            # than pick one: guessing `send` would mail a message off a typo,
            # and guessing `discard` would bin the user's own words.
            return (
                f"`!drafts {target_id}` doesn't say what to do with it. Use "
                f"`!drafts send {target_id}` or `!drafts discard {target_id}`."
            )
        return _drafts_listing(
            pending,
            lead=f"**{len(pending)} draft(s) waiting for your approval:**",
        )

    if target_id is not None:
        draft = next((d for d in pending if d.id == target_id), None)
        if draft is None:
            # One message for "no such draft", "not yours" and "already
            # answered" — the command must not become an oracle for which draft
            # ids exist, and the three read the same to the user.
            return _drafts_listing(
                pending,
                lead=f"Draft #{target_id} isn't waiting for your approval. Open right now:",
            )
    elif len(pending) == 1:
        draft = pending[0]
    else:
        return _drafts_listing(
            pending,
            lead=f"{len(pending)} drafts are waiting — say which:",
        )

    recipients = _visible_recipients(draft)
    if verb == "discard":
        try:
            drafts.discard(conn, draft.id, by=ctx.surface)
        except drafts.DraftError as e:
            return f"Couldn't discard #{draft.id}: {e}"
        # Commit before we say it happened. The Talk poller wraps its whole
        # batch — every conversation, every message — in one transaction and
        # hands us that connection, so an exception anywhere later in the batch
        # would roll this back after the user had already been told their draft
        # was gone. It would then reappear in `!drafts` and be nagged a day
        # later.
        conn.commit()
        return f"Discarded #{draft.id} — nothing was sent to {recipients}."

    # Commit the caller's transaction before handing off, for two reasons.
    #
    # The blocking one: `release` opens its **own** connection and commits a
    # `status='sending'` claim there before it touches SMTP (it has to — the
    # decision to send an irreversible message must be durable before the
    # message goes out, which is impossible inside a transaction it does not
    # own). The Talk poller hands `dispatch` its poll connection, which is
    # already mid-write by the time a `!command` is dispatched — the message
    # cache upsert and the poll cursor both sit in it uncommitted. Second writer
    # against first writer is `database is locked` after the full 30s busy
    # timeout, on the poll loop, every time. This is only reachable from Talk;
    # the web path opens its own connection and holds no write.
    #
    # The correctness one: the user's decision should be durable before the mail
    # is. Committing here costs the Talk poll batch its all-or-nothing property
    # for the messages already processed, which is the right trade — their side
    # effects are done and their cursor entries name messages we have finished
    # with, while a message later in the batch has not written a cursor entry
    # yet and is unaffected.
    ctx.conn.commit()

    # `release` then blocks on the network. Handlers run on the persistent
    # asyncio loop that also carries every Talk request, so the send goes to a
    # thread rather than stalling Talk for an SMTP conversation plus the IMAP
    # append to Sent.
    return await asyncio.to_thread(
        release_draft_reply, ctx.config, draft.id, recipients, by=ctx.surface,
    )


def _weak_drafts_discard(ctx: CommandContext, pending, target_id: int | None) -> str:
    """`!drafts discard` from a weak surface: no listing on a miss or a tie."""
    from istota.mail import drafts

    if target_id is not None:
        draft = next((d for d in pending if d.id == target_id), None)
        if draft is None:
            return f"Draft #{target_id} isn't waiting for your approval."
    elif len(pending) == 1:
        draft = pending[0]
    else:
        return f"{len(pending)} drafts are waiting. Say which: `!drafts discard <id>`."
    try:
        drafts.discard(ctx.conn, draft.id, by=ctx.surface)
    except drafts.DraftError as e:
        return f"Couldn't discard #{draft.id}: {e}"
    ctx.conn.commit()
    return f"Discarded #{draft.id}."


def parse_drafts_words(args: str) -> tuple[str, int | None] | str:
    """Read `!drafts`' arguments as (verb, draft id), or the refusal to say.

    The verb is ``""`` when none was written. Shared with the email answer
    reader (ISSUE-662), so a mailed `!drafts` reads exactly as a typed one.
    """
    words = (args or "").split()

    verb = ""
    if words and not words[0].lstrip("#").isdecimal():
        verb = words.pop(0).lower()
        if verb not in ("send", "discard", "list"):
            return (
                f"Don't know what `{verb}` means here. Try `!drafts`, "
                "`!drafts send <id>` or `!drafts discard <id>`."
            )

    target_id: int | None = None
    if words:
        token = words.pop(0)
        target_id = parse_task_id(token)
        if target_id is None:
            return f"`{token}` is not a draft id. Try `!drafts` to see the open ones."
    if words:
        return (
            f"Too many arguments. Try `!drafts {verb or 'send'} <id>`."
        )
    return verb, target_id


def release_draft_reply(config, draft_id: int, recipients: str, *, by: str,
                        language: str = "en") -> str:
    """Send a held draft and say what happened, in ``language``. Blocks on SMTP; never raises.

    Must run with no write transaction open on the caller's side, since
    `drafts.release` opens its own connection and commits a claim.
    ``recipients`` comes already rendered in ``language``.
    """
    from istota.mail import drafts

    try:
        message_id = drafts.release(config, draft_id, by=by)
    except drafts.DraftSentButUnrecorded as e:
        # Checked before the DraftError branch it belongs to. The mail is gone;
        # calling this "failed, try again" would be the one wrong thing to say.
        logger.error("!drafts send: draft %s sent but unrecorded: %s", draft_id, e)
        return _render_after_release(
            config, language, "draft.ack.sent_unrecorded", id=draft_id,
            recipients=recipients, message_id=e.message_id, error=e.cause,
        )
    except drafts.DraftError as e:
        return _render_after_release(config, language, "draft.ack.send_refused",
                                     id=draft_id, error=e)
    except Exception as e:  # noqa: BLE001 — SMTP failure; the row stays pending
        logger.warning("!drafts send failed for draft %s: %s", draft_id, e)
        return _render_after_release(config, language, "draft.ack.send_failed",
                                     id=draft_id, error=e)
    return _render_after_release(config, language, "draft.ack.sent", id=draft_id,
                                 recipients=recipients, message_id=message_id)


def _render_after_release(config, language: str, template_id: str, **values) -> str:
    """A release report in ``language``, read on a connection of its own.

    The release holds no connection the caller could lend, and this one only
    reads. A database that cannot be opened renders English, as `render` does
    for one it cannot read.
    """
    from istota.i18n import render

    if language == "en":
        return render.render(None, language, template_id, **values)
    try:
        with db.get_db(config.db_path) as conn:
            return render.render(conn, language, template_id, **values)
    except sqlite3.Error as exc:
        logger.warning("Could not open the database for a %s release report; using English: %s",
                       language, type(exc).__name__)
        return render.render(None, "en", template_id, **values)


@command("untrust", "Remove a trusted email sender: `!untrust sender@example.com`", weak="allowed")
async def cmd_untrust(ctx: CommandContext):
    from istota.mail import sender_flags

    conn, user_id, args = ctx.conn, ctx.user_id, ctx.args
    # An entry `!trust` stored as typed before ISSUE-1247 is removed by its
    # listed spelling; anything else by the address it reduces to.
    listed = args.strip().lower()
    if listed and db.remove_trusted_sender(conn, user_id, listed):
        return f"Removed `{listed}` from trusted senders."
    email = sender_flags.typed_address(args)
    if email is None:
        return "Usage: `!untrust sender@example.com`"

    removed = db.remove_trusted_sender(conn, user_id, email)
    if removed:
        return f"Removed `{email}` from trusted senders."
    return f"`{email}` is not in your trusted senders list. Note: senders in config files must be removed from the config."


def _flagged_address_span(address: str) -> str:
    # The address was chosen by a stranger: one line, and a backtick in it must
    # not close the code span around it.
    from istota.mail.support import flatten_prompt_header

    return "`" + flatten_prompt_header(address).replace("`", "'") + "`"


@command(
    "flagged",
    "List email senders flagged for suspected prompt injection, and which are held: `!flagged`",
    weak="refused",
)
async def cmd_flagged(ctx: CommandContext):
    from istota.mail import sender_flags

    refusal = _private_only(ctx, "your flagged senders")
    if refusal is not None:
        return refusal

    summaries = sender_flags.list_flags(ctx.conn, ctx.config, ctx.user_id)
    if not summaries:
        return "No flagged senders."

    lines = ["**Flagged senders** (suspected prompt injection):", ""]
    for summary in summaries:
        noun = "flag" if summary.count == 1 else "flags"
        held = "held now" if summary.holding else "not held"
        lines.append(
            f"- {_flagged_address_span(summary.address)}: {summary.count} {noun}, "
            f"last {summary.last_flagged_at[:10]}, {', '.join(summary.reasons)}; {held}"
        )
    lines.append("")
    lines.append("`!unflag sender@example.com` clears an address's flags.")
    return "\n".join(lines)


@command(
    "unflag",
    "Clear the suspected-injection flags on an email sender: `!unflag sender@example.com`",
    weak="refused",
)
async def cmd_unflag(ctx: CommandContext):
    from istota.mail import sender_flags

    refusal = _private_only(ctx, "your flagged senders")
    if refusal is not None:
        return refusal

    # A flag is keyed by whatever a From header held, so anything
    # `address_key` reads stays clearable.
    address = sender_flags.typed_address(ctx.args) or sender_flags.address_key(ctx.args.strip())
    if address is None:
        return "Usage: `!unflag sender@example.com`"

    removed = sender_flags.clear(ctx.conn, ctx.user_id, address)
    span = _flagged_address_span(address)
    if not removed:
        return f"{span} has no flags."
    noun = "flag" if removed == 1 else "flags"
    return f"Cleared {removed} {noun} on {span}. Mail already held still waits for your answer."


@command(
    "whatsapp",
    "Your WhatsApp number: `!whatsapp` shows it, `!whatsapp confirm` says it is still "
    "yours after it was set up on another phone",
    weak="refused",
)
async def cmd_whatsapp(ctx: CommandContext):
    from istota.transport.whatsapp import holds

    refusal = _private_only(ctx, "your WhatsApp number")
    if refusal is not None:
        return refusal
    verb = ctx.args.strip().lower()
    if verb not in ("", "confirm"):
        return "Usage: `!whatsapp` or `!whatsapp confirm`"
    binding = db.get_whatsapp_binding(ctx.conn, ctx.user_id)
    if binding is None:
        return "No WhatsApp number is set up for you."
    if binding.held_at is None:
        return "Your WhatsApp number is not on hold."
    if not verb:
        return (
            "Your WhatsApp number was set up on another phone, so I stopped answering "
            "there. If you changed phones or reinstalled WhatsApp, send `!whatsapp confirm`. "
            "If you did not, somebody else may have the number: do not confirm it, and tell "
            "the person who runs this assistant."
        )
    if ctx.surface == "whatsapp":
        return "Confirm it on the web or in Talk, or with the code from your email."
    if not holds.release(ctx.conn, ctx.user_id, by=ctx.surface):
        return "That could not be confirmed. Ask the person who runs this assistant."
    return "Confirmed. I answer on your WhatsApp number again. Send anything you wrote there once more."


def _relay_reply_in_room(ctx: CommandContext, origin: dict) -> str:
    """`!relay reply RELAY_ID <answer>` from the room a question was delivered to.

    Only a room relay is answerable here, and only from its own room, so an
    answer cannot arrive through a surface the question never went to. The
    caller holds the write transaction.
    """
    import json
    import uuid
    from istota.relay import relays as message_relays

    parsed = re.match(r"^reply +(\S+)(?: (.*))?$", ctx.args, re.DOTALL)
    if ctx.surface not in ("web", "talk") or parsed is None:
        return "Use !relay reply RELAY_ID <answer>."
    relay = ctx.conn.execute(
        "SELECT surface,destination FROM message_relays WHERE id=? AND recipient_user_id=?",
        (parsed[1], ctx.user_id),
    ).fetchone()
    if relay is None:
        return message_relays._REPLY_NOTICES["unavailable"]
    if relay["surface"] == "whatsapp":
        return "Send !relay reply RELAY_ID <answer> from your bound WhatsApp conversation."
    if relay["surface"] == "sms":
        return "Send !relay reply RELAY_ID <answer> by SMS from your registered number."
    if json.loads(relay["destination"] or "{}").get("room_token") != origin.get("room_token"):
        return "Answer this relay in the room its question reached you."
    outcome = message_relays.accept_reply(
        ctx.conn, ctx.config, actor_user_id=ctx.user_id, relay_id=parsed[1], surface=ctx.surface,
        inbound_id=f"{ctx.surface}:command:{uuid.uuid4().hex}", text=parsed[2] or "",
    )
    return message_relays._REPLY_NOTICES[outcome]


_RELAY_APPROVAL_TEXT = {
    "user": "approved by the asker",
    "clean_turn": "sent without approval (the asker named the recipient, and nothing ran first)",
}


@command("relay", "Manage private relays: `!relay reply RELAY_ID <answer>`, `!relay block USER_ID`, `!relay unblock USER_ID`, `!relay blocked`, `!relay list`, `!relay show RELAY_ID`, `!relay cancel RELAY_ID`", weak="checked")
async def cmd_relay(ctx: CommandContext):
    from istota.relay import relays as message_relays
    from istota.relay.requests import RequestError

    # `show` reads a relay's question and answer; `unblock` widens who may ask.
    verb = (ctx.args.split() or [""])[0]
    if verb in ("show", "unblock"):
        refusal = _weak_refusal(ctx, "Showing a relay" if verb == "show" else "Unblocking someone")
        if refusal is not None:
            return refusal

    try:
        origin = message_relays.private_origin(ctx.conn, ctx.config, actor_user_id=ctx.user_id,
                                               surface=ctx.surface, conversation_token=ctx.conversation_token)
        await message_relays.verify_private_audience(ctx.config, actor_user_id=ctx.user_id, origin=origin)
    except RequestError:
        return "Relay commands require a verified private conversation."
    from istota.relay.requests import write_transaction
    with write_transaction(ctx.conn):
        try:
            message_relays.validate_origin(ctx.conn, ctx.config, actor_user_id=ctx.user_id, origin=origin)
        except RequestError:
            return "Relay commands require a verified private conversation."
        words = ctx.args.split()
        if words and words[0] == "reply":
            return _relay_reply_in_room(ctx, origin)
        if words == ["list"]:
            rows = message_relays.list_relays(ctx.conn, actor_user_id=ctx.user_id)
            return "\n".join(f"{r['id']}: {r['state']} (return {r['return_state']})" for r in rows) or "No relays."
        if len(words) == 2 and words[0] == "show":
            row = message_relays.get_relay(ctx.conn, actor_user_id=ctx.user_id, relay_id=words[1])
            if row is None:
                return "Relay unavailable."
            result = f"Relay {row['id']}: {row['state']} (return {row['return_state']})."
            if row['destination_label']:
                result += f"\nDestination: {row['destination_label']}"
            if row['approval']:
                result += "\nApproval: " + _RELAY_APPROVAL_TEXT.get(row['approval'], row['approval'])
            if row['content_expires_at']:
                result += f"\nContent retained until {row['content_expires_at']} UTC."
            if row['question'] is not None:
                result += f"\nQuestion: {row['question']}"
            if row['answer_text'] is not None:
                result += "\n\n" + message_relays.answer_body(row, row['answer_text'])
            return result
        if words == ["blocked"]:
            blocked = message_relays.list_blocks(ctx.conn, actor_user_id=ctx.user_id)
            return "Blocked from asking you: " + (", ".join(row["asker_user_id"] for row in blocked) or "nobody")
        if len(words) != 2 or words[0] not in ("block", "unblock", "cancel"):
            return "Use !relay block USER_ID, !relay unblock USER_ID, !relay blocked, !relay list, !relay show RELAY_ID, or !relay cancel RELAY_ID."
        action, target = words
        try:
            if action == "cancel":
                message_relays.cancel_relay(ctx.conn, actor_user_id=ctx.user_id, relay_id=target)
                return "Relay cancelled."
            if target not in ctx.config.users:
                return "User unavailable."
            if action == "block":
                message_relays.block(ctx.conn, actor_user_id=ctx.user_id, asker_user_id=target)
                return f"Blocked relay questions from {target}."
            message_relays.unblock(ctx.conn, actor_user_id=ctx.user_id, asker_user_id=target)
            return f"Unblocked relay questions from {target}."
        except RequestError:
            return "Relay unavailable."


@command("arr", "Request media without a model turn: `!arr search film <title>`, `!arr add film <tmdb-id>`, `!arr add show <tvdb-id> [monitor]`, `!arr add album <mbid>`, or a result number for the id", weak="refused")
async def cmd_arr(ctx: CommandContext):
    """Search the arr stack and add to its Wanted list, through the servarr skill.

    The skill's access table decides who may: an admin or a `[servarr]
    requesters` user, with the stack's own add defaults for a requester.
    """
    import asyncio

    # The same reason as `!usage`: the Talk poller hands over its open write
    # transaction, and what follows is up to a minute of network calls.
    if ctx.conn is not None:
        try:
            ctx.conn.commit()
        except sqlite3.Error:
            logger.debug("!arr could not commit the caller's transaction", exc_info=True)

    from istota.skills.servarr.chat import run_command

    return await asyncio.to_thread(
        run_command, ctx.config, ctx.user_id, _room_token(ctx), ctx.args,
    )
