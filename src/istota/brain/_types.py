"""Brain protocol — the boundary between executor orchestration and model invocation.

The executor composes the prompt, the env and the sandbox configuration and
hands a BrainRequest to the brain. The brain owns everything from "we have a
prompt and an env" through "we have a result + trace": building the model call,
running it, parsing streaming events, and retrying on transient API errors.
Result post-processing (malformed-output detection, CM-aware composition) and
deferred file processing stay in the executor.

The prompt is not one string. It reaches the brain on three channels with
different authority — the task material as ``prompt``, Istota's own standing
instructions as ``composed_system_prompt_path``, and the operator's file as
``custom_system_prompt_path`` — so that a brain which compacts its own message
history cannot compact away the instructions that define the assistant.
``BrainRequest`` documents each one. A direct text-only caller supplies only
the first and is unaffected.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from istota.sandbox.vpn_route import VpnRoute

from ._events import StreamEvent
from ._steering import SteerFeed

if TYPE_CHECKING:
    from istota.session.tools import WebFetchPolicy
    from istota.usage.telemetry import BrainUsage


@dataclass(frozen=True)
class ImageInput:
    """One prepared image attachment, ready for whichever vision path applies.

    `path` is the normalized file the model is allowed to read, always
    `Path.resolve()`d: `build_bwrap_cmd`'s `_bind` uses the resolved source as
    the in-namespace destination, so on a deployment whose `temp_dir` sits
    behind a symlink an unresolved path names a file that does not exist inside
    the sandbox.

    `media_type` is derived from the decoded Pillow format and the format the
    rewrite chose — never from the sender's extension or claimed MIME type —
    and is always one of `image/png`, `image/jpeg` or `image/webp`, which every
    provider this deployment reaches accepts.

    `display_name` is the basename shown to the model. No image bytes and no
    OCR text travel on this record: each brain reads the file itself, at the
    last moment, so nothing large lands in a task row or a log line.
    """

    path: Path
    media_type: str
    display_name: str


@dataclass(frozen=True)
class HarnessSpec:
    """What the executor hands a CLI brain to run its tools in the tool server.

    Built by the executor because ``ClaudeCodeBrain`` sees only its own config
    block. ``BrainRequest.harness`` is ``None`` on a text-only request; a
    ``claude_code`` request with tools and no harness is refused.
    """

    # The CLI's whole environment.
    cli_env: dict[str, str]
    # `{temp_dir}/.harness/{user_id}/task_{id}`, created by the executor; each
    # harness makes its own directory under it.
    harness_root: Path
    bash_spill_full_output: bool = True
    # The daemon-side WebFetch policy, from `[brain.native.web_fetch]`; `None`
    # when the grant leaves it out or the tool is disabled. The harness serves
    # it to the CLI from a second MCP server, `istota_web`.
    web_fetch: "WebFetchPolicy | None" = None
    # The control directory the tool server's wrap binds read-only: the task's,
    # or a direct caller's `DaemonSandbox.control_dir`. The harness puts the
    # tool server's hello and call gate there. `None` only where nothing is
    # wrapped; under a real wrap the harness then refuses to start, since
    # nothing it could write would be visible in the namespace.
    control_dir: Path | None = None


class ToolObserver(Protocol):
    """What the model calls and what comes back, as the brain sees it. The calls of one
    step come before their results. The brain catches whatever it raises."""

    def called(self, name: str, args: object) -> None: ...

    def returned(self, name: str, text: str) -> None: ...


@dataclass
class BrainRequest:
    """Inputs the brain needs to execute one task attempt.

    Three text channels reach the model, and they are distinct on purpose:

    - ``prompt`` — the task material, sent as the model's user turn (stdin on
      the headless CLI path, the initial
      ``UserMessage`` on the native path). Native compaction may summarize it.
    - ``composed_system_prompt_path`` — Istota's own standing instructions,
      composed by the executor and sent with *system* authority, outside
      anything compaction can reach.
    - ``custom_system_prompt_path`` — the operator's own file, with each
      backend's existing override semantics preserved.
    """

    # The user turn. When ``composed_system_prompt_path`` is set, Istota's
    # standing instructions travel there instead of being prefixed onto this,
    # so what remains here is task material: retrieved memory, conversation and
    # confirmation history, the request itself and its attachments.
    prompt: str
    allowed_tools: list[str]
    cwd: Path
    env: dict[str, str]
    timeout_seconds: int

    # Model selection (empty string = brain default)
    model: str = ""
    effort: str = ""

    # Advisor model (anthropic-namespace brains only; empty = no advisor).
    # A canonical model ID, resolved the same way as `model`. When empty, the
    # brain suppresses the CLI's own `advisorModel` settings-file channel
    # (`CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1`) so a host's `~/.claude/settings.json`
    # can't turn an advisor on behind this field's back. NativeBrain ignores it.
    advisor: str = ""

    # Optional: override system prompt with a file's contents.
    #
    # The *operator's* file (`config/system-prompt.md` under
    # `custom_system_prompt`), and the older of the two system channels. It
    # stays optional in the strict sense: a configured path that no longer
    # exists is omitted rather than failing the attempt, which is the behaviour
    # every deployment has today. Each backend keeps its own override position
    # for it — ClaudeCodeBrain passes `--system-prompt-file`, which *replaces*
    # the CLI's default harness prompt; NativeBrain appends it after its
    # built-in coding block.
    custom_system_prompt_path: Path | None = None

    # Istota's own composed standing instructions, written by the executor to
    # `system_prompt.txt` in the task's control directory. The system half of
    # `executor.ComposedPrompt`: identity, execution constraints, emissaries,
    # persona, accessible resources, tool descriptions, rules, response
    # guidelines, the skills changelog and the eager skill bodies.
    #
    # A third channel rather than a reuse of the field above, because the two
    # have different owners and different contracts:
    #
    # - `None` means this caller has no Istota-composed standing instructions.
    #   That is the default and it is what every direct text-only caller (the
    #   sleep cycle, shared-block synthesis, health OCR and explanation, the
    #   code reviewer, conversation triage) passes, so their behaviour is
    #   unchanged.
    # - A non-`None` value is *required* input. A brain must not quietly ignore
    #   it because the file disappeared: the Claude CLI path emits its flag and
    #   lets the CLI refuse to start, and the native path reads the file with no
    #   `exists()` branch. The existing brain error boundary turns either into
    #   an ordinary failed `BrainResult`. Silent omission would run the task
    #   with the user half alone — no persona, no rules, no tool descriptions —
    #   which is ISSUE-375 recreated by a filesystem race.
    #
    # Carried across a reroute by `_run_fallback`'s `dataclasses.replace`, which
    # names it nowhere, so both prompt channels reach the fallback brain intact
    # and each backend consumes the split its own way.
    #
    # **Must be absolute**, and the producer is what has to guarantee it: a
    # relative value names a different file on each backend and would survive a
    # reroute between them. NativeBrain opens it in the *daemon* process, so it
    # would resolve against the daemon's cwd; the Claude CLI resolves it itself,
    # inside the sandbox, against the task's chdir target.
    # `custom_system_prompt_path` never had
    # the problem because it comes from a resolved config path.
    composed_system_prompt_path: Path | None = None

    # The `claude` CLI's settings document (`claude_code.cli_settings_document`),
    # written by the executor beside the system half and passed as `--settings`.
    # Same rules as that path: absolute, required once set. NativeBrain reads
    # nothing from it; it is carried so a reroute onto a CLI brain keeps it.
    cli_settings_path: Path | None = None

    # Whether the brain should stream events for progress callbacks. When
    # False, the brain may pick a faster non-streaming path if it has one.
    streaming: bool = True

    # Stream events forwarded to the caller (per ToolUseEvent, TextEvent,
    # ContextManagementEvent, and a TaskNotificationEvent where a late steer's
    # turn begins). The executor wraps
    # this to filter for tool-use vs text and rate-limit Talk progress.
    on_progress: Callable[[StreamEvent], None] | None = None

    # Returns True if the task has been cancelled and execution should stop.
    # Polled between events; the brain kills its subprocess and returns
    # stop_reason="cancelled".
    cancel_check: Callable[[], bool] | None = None

    # Returns any steering messages (raw user text) that have arrived for this
    # task since the last call, marking them consumed (`!steer`). NativeBrain
    # polls this off its event loop and injects each as a user turn at the next
    # loop boundary; ClaudeCodeBrain writes each to the CLI's stdin, on a run
    # with tools only. ``None`` = no steering channel, which is every caller
    # but a task. The executor supplies it only when the resolved brain
    # ``supports_steering``. A feed rather than a bare callable
    # so a run that starts over from ``prompt`` can be given the notes again:
    # whoever starts it calls ``rewind()`` first.
    poll_steers: SteerFeed | None = None

    # Told of every tool call and result: the outbound checkpoint, on a task. A
    # reroute's copy keeps it, so one attempt is one record. None for a direct caller.
    tool_observer: ToolObserver | None = None

    # Called with the subprocess PID after spawn (for !stop support), and with
    # 0 once that child is reaped (`report_child_reaped`, ISSUE-823).
    on_pid: Callable[[int], None] | None = None

    # Per-task cgroup v2 directory (A6), already created with its limits
    # written, or None where the deployment has no delegated subtree.
    #
    # Read by every brain that spawns its own subprocess, which is how the
    # child gets placed *before* it execs — membership is inherited at fork, so
    # the executor's `on_pid` callback arrives too late to catch anything the
    # child forked on the way up, and bwrap forks every time (ISSUE-285).
    # NativeBrain spawns a fresh child per Bash execution and never calls
    # `on_pid` at all.
    task_cgroup: Path | None = None

    # Wraps the tool server's command (bubblewrap): the brain builds the raw
    # command and calls tool_server_wrap(cmd) before exec. Returning the cmd
    # unchanged is the no-op default. The namespace has no Claude runtime, no
    # credential and no system-prompt bind; NativeBrain's tool server and the
    # CLI tool harness's are the same process, so one wrap serves both.
    #
    # There used to be a second field, the CLAUDE profile around the `claude`
    # CLI itself, and two fields so that a reroute could not carry the wrong
    # profile across (ISSUE-389). The CLI runs outside the sandbox now, so
    # there is one wrap and nothing to carry wrongly.
    tool_server_wrap: Callable[[list[str]], list[str]] | None = None

    # Run the CLI unwrapped with its tools in the tool server
    # (`brain/_tool_harness.py`). Set on every `claude_code` request with
    # tools; a text-only request has none. The reroute's `dataclasses.replace`
    # does not name it, so it crosses unchanged and only ClaudeCodeBrain reads
    # it.
    harness: HarnessSpec | None = None

    # Filesystem roots for the tool server's file tools (NB-1), on either
    # brain. Under bwrap they are the error-message layer above the namespace;
    # without it they are the only confinement. ``None`` = unconfined
    # (dev / unsandboxed).
    fs_read_roots: list[Path] | None = None
    fs_write_roots: list[Path] | None = None
    # RO carve-outs nested inside a write root — bwrap expresses these by
    # re-binding a subdirectory read-only after its parent; containment alone
    # cannot. Empty is the unconfined/no-carve-out case.
    fs_write_denied_roots: list[Path] = field(default_factory=list)

    # The framework DB path, for brains that need a local writable dir of their
    # own (NativeBrain's OpenRouter catalog cache uses its parent). Passed
    # explicitly rather than read out of ``env``: ``env`` is the *sandbox*
    # environment and no longer carries ISTOTA_DB_PATH — that goes to the skill
    # proxy instead, since the model must not hold a path to a database.
    # ``None`` for direct brain callers that build no task env.
    db_path: Path | None = None

    # Which task attempt this request *is*. Daemon-side facts, passed
    # explicitly for the same reason ``db_path`` is: ``env`` is the *sandbox*
    # environment, which carries only what the model may see, and a brain that
    # read its own identity back out of it would be reading a value the task
    # can rewrite. Only NativeBrain uses them today — to name and head the
    # per-attempt session log — and every other brain ignores them.
    #
    # The zero defaults are load-bearing rather than filler: a direct brain
    # call (the sleep cycle, the REPL, a test) has no task behind it, and the
    # session log declines to open a file for one instead of writing a
    # ``task-0-0`` that would collide across every such call. ``_run_fallback``
    # copies the request with ``dataclasses.replace``, which names none of
    # these, so a reroute carries the identity across untouched — which is what
    # files the fallback brain's own log against the same attempt rather than a
    # nameless one, and what leaves ``is_fallback`` below as the only thing in
    # it that names which brain ran.
    task_id: int = 0
    attempt: int = 0
    user_id: str = ""
    source_type: str = ""
    conversation_token: str = ""
    is_group_chat: bool = False

    # Whether this request *is* the fallback run of a rerouted attempt
    # (ISSUE-378). Set by ``executor._run_fallback`` and by nothing else: a
    # reroute deliberately increments neither ``attempt`` nor the task's
    # ``attempt_count``, so nothing a brain writes per attempt says which of
    # the two brains it came from. This is the
    # request-side twin of ``task_usage.is_fallback``, which is what the two
    # spend rows are keyed apart on, and it exists so a native session log can
    # be joined to the right one of them. Every other brain ignores it.
    is_fallback: bool = False

    # A per-request turn cap below the brain's own (an assignment wake's
    # `per_wake_turns`). NativeBrain runs `min(config.max_turns, max_turns)`;
    # the Claude Code brains have no turn limit to pass and ignore it. None
    # leaves the brain's configured cap alone.
    max_turns: int | None = None

    # `Reach.egress_hosts`, for the daemon-side WebFetch: None for any public host.
    # On the request so a reroute across brains keeps it. A direct caller grants
    # no WebFetch, so its None is never read.
    egress_hosts: frozenset[str] | None = None
    # `egress-refused.jsonl` in the task's control directory.
    egress_log: Path | None = None
    # `Reach.egress_subject`, for what the daemon-side WebFetch says when it refuses.
    egress_subject: str | None = None
    # `config.vpn.route("web_fetch")`, for the daemon-side WebFetch. As with `egress_hosts`,
    # a direct caller grants no WebFetch, so its default is never read.
    vpn: VpnRoute = VpnRoute()
    # `webui.origin.own_hosts`, which the daemon-side WebFetch refuses.
    own_hosts: tuple[str, ...] = ()
    # The outbound checkpoint's socket, which the daemon-side WebFetch asks.
    outbound_socket: str = ""
    # `Checkpoint.hold_seconds` and `Checkpoint.strict`, beside it.
    outbound_hold_seconds: float = 0.0
    outbound_strict: bool = False

    # ClaudeCodeBrain-specific: optional fallback file the model writes its
    # final result to when stream parsing fails. Other brains may ignore.
    result_file: Path | None = None


    # Prepared image attachments for this task, in sender order
    # (``image_attachments.prepare_image_attachments`` produces them). Empty for
    # every caller that builds a text-only request, which is all of them but the
    # task path.
    #
    # Each brain owns the provider-specific conversion, at the last moment:
    # NativeBrain base64-encodes into initial content blocks, the Claude Code
    # brains name the paths in a mandatory ``Read`` directive. So no image bytes
    # and no base64 ever ride on the request itself — nothing large reaches a
    # task row or a log line, and the executor learns no provider wire format.
    #
    # A fallback copy is ``dataclasses.replace(req, model=…, effort=…,
    # advisor=…)``, which names no other field, so this carries across a reroute
    # untouched and the fallback brain makes its own capability decision.
    images: list[ImageInput] = field(default_factory=list)


@dataclass
class BrainResult:
    """Outputs of one brain.execute() call.

    actions_taken and execution_trace are JSON-encoded strings (or None
    when not applicable) — same shape as the original executor returns,
    so downstream DB writes and post-processing stay unchanged.

    stop_reason is a short tag describing how execution ended; the
    executor uses it to decide retry vs cancel vs fail.
    """

    success: bool
    result_text: str
    actions_taken: str | None = None
    execution_trace: str | None = None
    # completed/cancelled/timeout/oom/transient_api_error/error/not_found,
    # plus "usage_limit" (the brain hit a subscription/quota/billing limit — a
    # persistent "brain unavailable" condition the executor reroutes to the
    # configured fallback brain and which opens the availability breaker).
    stop_reason: str = "completed"

    # Per-attempt token + cost telemetry, normalized across brains
    # (`istota.usage.telemetry.BrainUsage`). Every brain that can measure sets this on
    # *every* return, success or failure — tokens are spent either way.
    # ClaudeCodeBrain builds it from the CLI's terminal frame plus the
    # per-request `message_delta` frames; NativeBrain converts its `TaskUsage`
    # at the boundary.
    usage: "BrainUsage | None" = None

    # Which brain produced this result, for the usage row's `brain_kind`. Set by
    # the brain rather than threaded from the executor's construction site, so
    # it stays correct on the fallback path for free — there the executor's own
    # variable no longer describes the result it holds.
    brain_kind: str = ""

    # The model the brain actually invoked (canonical ID). Each brain sets this
    # to the model it used so the executor can record it on the task row and
    # surface it (e.g. in the web-chat message meta). Empty when the brain can't
    # determine it — the executor then falls back to the requested model.
    model_used: str = ""

    # The effort the brain actually ran with. Same contract as `model_used`
    # above and added for the same reason (ISSUE-418): a brain fills its own
    # configured default into a `dataclasses.replace` copy of the request, so
    # the executor's own `req.effort` no longer describes the attempt and
    # `task_usage.effort` recorded the empty string for every unpinned task —
    # which `!usage --by effort` and the admin usage surfaces read. Empty when
    # the brain has none to report, and the executor then falls back to the
    # requested effort, exactly as it does for the model.
    effort_used: str = ""

    # The effort asked for, after the brain's own default was filled and
    # before it was clamped to what the model supports. `effort_used` is the
    # clamped level ("" when the model takes none); the executor records both
    # in the trace when they differ.
    effort_requested: str = ""

    # True when the run reached the model and may have executed tools before
    # failing, so re-running the same prompt would repeat those side effects
    # (a re-sent email, a re-applied edit). Set by the paths that reclassify a
    # *successful* CLI result frame carrying a provider error banner: the CLI
    # ran to completion, so the in-brain retry loop must not re-invoke it —
    # the failure reroutes to the fallback brain instead (ISSUE-212).
    # Default False keeps every existing return site behaving as before.
    work_committed: bool = False

    # The HTTP status of a provider failure that a repeat of the request cannot
    # change (a bad key, an unknown model, a prompt that is too long), from the
    # CLI's own `api_error_status`. None for every other outcome, a usage limit
    # that arrives as a 400 included. The executor puts it on the task, where
    # the scheduler reads it: the text alone does not say (ISSUE-1530).
    permanent_api_status: int | None = None

    # What the model had written when a stop that discards the answer fired
    # (ISSUE-372). The `max_turns` / `loop_detected` backstops already deliver
    # the last text-bearing turn under a marker; the two stops a person is most
    # likely to see — a wall-clock timeout and a `!stop` cancel — returned a
    # fixed string and threw 29 minutes of narration away.
    #
    # Deliberately a *separate* field rather than an addition to `result_text`:
    # the executor drops `stop_reason` and the scheduler dispatches on
    # `result_text` by string match, and cancel is matched by exact equality in
    # three places (`scheduler.py`). Appending to `result_text` would send a
    # cancelled task back through the retry ladder. Keeping it separate means
    # every existing match stays byte-identical and the persistence and
    # delivery paths opt in by naming this field.
    #
    # None when the run produced no text at all, which is not the same as "".
    partial_text: str | None = None


class Brain(Protocol):
    """The single boundary every brain implementation satisfies.

    Beyond the actual model call (``execute``), each brain owns its model
    namespace — canonical IDs, provider aliases, and how role aliases like
    ``smart`` map to a real model. Centralizing this on the Brain interface
    means a future OpenRouter / Anthropic-direct backend can ship its own
    naming scheme without any caller changes; consumers always go through
    ``make_brain(config.brain).resolve_*``.
    """

    # The model namespace this brain resolves alias names in. Operators
    # key a per-namespace alias override on this string (``[models.aliases.<name>]``
    # sub-table). ``ClaudeCodeBrain`` uses ``"anthropic"`` (Anthropic model
    # IDs); ``NativeBrain`` uses ``"openai_compat"`` (its provider label). A
    # namespace *label* rather than the brain *kind*, so brains that speak one
    # vocabulary share one key.
    model_namespace: str

    def execute(self, req: BrainRequest) -> BrainResult: ...

    @property
    def supports_steering(self) -> bool:
        """Whether this brain can accept a steering message mid-run (`!steer`).

        A steering-capable brain drains ``req.poll_steers`` while it runs and
        gives each to the model as a user turn without restarting the task:
        NativeBrain at its loop boundaries, ClaudeCodeBrain through the CLI,
        which takes one in at the next tool boundary.
        The command layer reads this (plus a v1 kind allowlist) to decide whether
        to accept a steer or refuse gracefully. Defaults ``False`` so a brain
        that hasn't opted in is never asked to steer.
        """
        return False

    @property
    def default_model(self) -> str:
        """This brain's own configured default model, unresolved.

        The model a request that pins none runs on, read from this brain's own
        config block (``[brain.native] model``, ``[brain.claude_code] model``).
        Empty means the backend's own idea of a default — the CLI's for
        ``claude_code``, the endpoint's for native.

        It is on the protocol because the *question* is per-brain and the
        answer used to be deployment-wide: a single top-level `model` was
        applied to every brain, shadowing each brain's own (ISSUE-418). Every
        surface that reports "what does this deployment run by default" now
        asks the brain that would run the task. Declared here with a default so
        a third-party brain that never grew one still satisfies the protocol.
        """
        return ""

    @property
    def default_effort(self) -> str:
        """This brain's own configured default effort. Empty = the model's own."""
        return ""

    def with_defaults(self, req: BrainRequest) -> BrainRequest:
        """``req`` with this brain's own defaults filled in where it pinned none.

        Idempotent, and called from **two** places for two different reasons.
        Each brain applies it inside ``execute``, which is what covers the
        direct brain callers that never go through the executor. The executor
        applies it before ``execute`` so that ``req.model`` and ``req.effort``
        are the *effective* values at every site downstream of the request —
        ``task_usage``'s two columns and ``model_used``'s fallback both read
        them, and a brain that defaults on a copy leaves those holding the
        empty string for every unpinned task.

        The identity default is correct for a brain with no configured default
        of its own, and keeps a third-party brain conforming without a change.
        """
        return req

    def resolve_alias(self, alias: str) -> tuple[str | None, str | None] | None:
        """Resolve a ``!model <alias>`` name to ``(model_id, effort)`` or None.

        Accepts an optional orthogonal ``:effort`` modifier on any reference
        (``opus:high``, ``smart:low``, ``claude-opus-5:xhigh``): the base name
        resolves through the brain's alias table (tiers + shortcuts + canonical
        passthrough) and the modifier's effort wins over the entry's own default
        effort. Returns None for an unknown name.
        """
        ...

    def resolve_model_name(self, name: str | None) -> str:
        """Resolve any name (role, provider alias, canonical ID) to a canonical ID.

        Returns ``""`` for empty/None so callers can pass through to the
        brain default. Pass-through for unknown names — keeps backward
        compat for raw model IDs typed directly into config.
        """
        ...

    def effective_default_model(self) -> str:
        """Resolved configured default, or empty for the backend default."""
        ...

    def is_valid_model_reference(self, name: str) -> bool:
        """Whether a reference is usable in this brain's model namespace."""
        ...

    def list_aliases(self) -> list[tuple[str, str | None, str | None]]:
        """Return the merged alias table (roles + provider aliases) for display."""
        ...

    def validate_alias_override(self, name: str, target: str) -> list[str]:
        """Return human-readable warnings for an operator alias override.

        Called once per ``[models.aliases]`` entry at config-load time so the
        operator sees obvious typos in their logs immediately, rather than
        finding out at runtime when a task fails. Empty list = no warnings.
        Brains that don't care about this can return ``[]``.
        """
        ...


@dataclass
class BrainConfig:
    """Selects which brain to use and shared brain-level knobs.

    Per-brain settings (e.g. OpenRouter API key) live in their own nested
    config blocks added in later phases.
    """

    kind: str = "claude_code"  # "claude_code" (only option in phase 1)
