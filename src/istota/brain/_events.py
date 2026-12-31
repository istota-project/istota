"""Stream event types and the Claude Code stream-json parser.

The event types are the brain-agnostic surface that the executor and
progress callbacks consume. Different brain implementations are responsible
for adapting their underlying transport (subprocess stdout, SSE, etc.)
into these events.

The parser here is specific to Claude Code's --output-format stream-json;
other brains will produce the same events from different sources.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

# Tool-use rendering moved to istota.agent.events in Phase 0 of the agent-loop
# migration (brain-agnostic; reused by the native loop). Re-exported here so
# existing imports from this module keep working.
from ..agent.events import _TOOL_EMOJI, _describe_tool_use, _lone_relay_ask, _lone_secret_link, _tool_invocation  # noqa: F401
from ..agent.events import canonical_tool_name

if TYPE_CHECKING:
    from ._types import ToolObserver

logger = logging.getLogger("istota.brain.events")


@dataclass
class ToolUseEvent:
    tool_name: str
    description: str
    # The brain's own id for this tool call. ClaudeCodeBrain threads the
    # stream-json tool_use block id; NativeBrain threads the provider tool_call
    # id. An empty string means "this brain doesn't expose one" — it is NOT a
    # shared value to correlate against (every call would collide on ""), so
    # consumers that key chips by id must treat "" as "no correlation".
    tool_call_id: str = ""
    # The literal, untruncated command this call ran (Bash only; "" otherwise).
    # Threaded into the execution_trace so the sleep cycle can quote the verified
    # invocation when distilling a playbook, instead of the paraphrased
    # `description` (ISSUE-174 fix 1). Empty = no meaningful command string.
    invocation: str = ""
    # This call is exactly one `istota-skill relay ask` and nothing else
    # (`agent.events._lone_relay_ask`, over the raw input). The clean-turn relay
    # rule authorizes on it; `description` only says the output is hidden.
    lone_relay_ask: bool = False
    # This call is exactly one secret-link verb (`agent.events._lone_secret_link`).
    # A link asked for otherwise carries a caution (#1001).
    lone_secret_link: bool = False
    # Every tool the frame called, this one first. The parser returns one event
    # per line, so a second call in the frame has no event of its own.
    frame_tools: tuple[str, ...] = ()


@dataclass
class TextEvent:
    text: str


@dataclass
class TextDeltaEvent:
    """An *incremental* fragment of the assistant's answer text.

    Unlike ``TextEvent`` (a complete text block), this carries one streaming
    delta as it is produced. NativeBrain emits these per provider ``TextDelta``;
    ClaudeCodeBrain emits them by parsing the CLI's ``--include-partial-messages``
    ``stream_event`` frames (``content_block_delta`` / ``text_delta``). The
    executor coalesces them into ``text_delta`` task events for stream surfaces
    only (push surfaces never see them); the trailing whole-block ``TextEvent``
    that follows the same text is deduped once any delta has flowed."""
    text: str


@dataclass
class ResultEvent:
    success: bool
    text: str
    # The whole terminal frame, uninterpreted. `_events` stays a parser and
    # `istota.usage.telemetry` owns the interpretation, so a CLI schema change touches one
    # pure, unit-tested function rather than this module.
    raw: dict | None = None


@dataclass
class RequestUsageEvent:
    """Final usage for one API request, from a ``message_delta`` frame.

    This is the right source for per-request measures and the ``assistant``
    frames are not, on four counts: it needs no `message.id` dedup, it carries
    the true output token count (an `assistant` frame carries a per-content-block
    snapshot — 4 and 1 against real values of 119 and 28 on the capture), it
    arrives exactly once per request, and emitting it does not fight the parser.
    That last one decides it: `parse_stream_line` returns one event per line, and
    the `assistant` branch already ends in a priority ladder returning a
    `ToolUseEvent` / `TextEvent` / `ThinkingEvent`. Emitting usage there would
    consume the return slot and drop the tool event, costing a tool chip on the
    live surface, an `actions_taken` entry and the `execution_trace` entry the
    sleep cycle reads for playbook extraction. The `stream_event` branch already
    returns None for these frames, so emitting here consumes nothing.

    ``prompt_tokens`` is input + cache read + cache write — the whole prompt the
    model saw, which is what the context window bounds.
    """

    prompt_tokens: int
    output_tokens: int
    model: str = ""
    # From `parent_tool_use_id` on the *wrapper*, not the inner event. A
    # sub-agent's context is not this agent's context.
    is_subagent: bool = False
    # From `context_management` on the inner event. A compaction replays the
    # previous response, so counting it as a request inflates `model_requests`
    # with no real request behind it.
    compacted: bool = False


@dataclass
class RateLimitEvent:
    """A live quota posture, emitted early in a run.

    Recorded, not acted on. The fallback breaker currently learns about a
    subscription limit only by hitting it and parsing the banner; storing the
    posture is what makes a preemptive trip specifiable later.
    """

    info: dict


@dataclass
class ContextManagementEvent:
    """Marker: context management fired, conversation was compacted."""
    pass


@dataclass
class TaskNotificationEvent:
    """A new main-agent turn began after one that had answered.

    Parsed from a background task's notification, and sent to ``on_progress`` by
    ClaudeCodeBrain when a late `!steer` note gets a turn of its own.
    """
    pass


@dataclass
class SteerEvent:
    """A `!steer` note the model got with its latest request.

    Sent to ``on_progress`` once per note, whatever number of runs it is given
    to. The trace of each run has its own entry.
    """
    text: str


@dataclass
class InitEvent:
    """The CLI's ``system``/``init`` frame: the tools and MCP servers it loaded.

    Only a frame whose ``tools`` is a list becomes one, so a synthetic frame
    with neither key still parses to nothing. The tool harness reads it to
    fail closed on anything it did not ask for; every other consumer ignores
    it, and it never reaches ``on_progress`` or the trace.
    """
    tools: tuple[str, ...]
    # `(name, status)` per entry; any other key in the frame is ignored.
    mcp_servers: tuple[tuple[str, str], ...]


@dataclass
class ToolEndEvent:
    """A tool call finished. NativeBrain only — ClaudeCodeBrain's stream-json
    has no tool-completion frame, so it never emits this."""
    tool_name: str
    tool_call_id: str
    success: bool       # from AgentEvent.is_error (inverted)
    duration_ms: int    # measured in the agent loop


@dataclass
class ToolProgressEvent:
    """Incremental output during a single tool call. NativeBrain only."""
    tool_name: str
    tool_call_id: str
    text: str


@dataclass
class ThinkingEvent:
    """A complete extended-thinking / reasoning block. ClaudeCodeBrain emits the
    ``claude`` CLI's whole ``thinking`` content blocks (one per block, deduped by
    block id). The executor maps this to a ``thinking`` task event on stream
    surfaces only (web/repl); push surfaces drop it. When the CLI also streams
    ``thinking_delta`` partials (``--include-partial-messages``), the executor
    drops this whole block as redundant once any ``ThinkingDeltaEvent`` flowed."""
    text: str


@dataclass
class ThinkingDeltaEvent:
    """An *incremental* fragment of the assistant's extended thinking. NativeBrain
    emits these as the OpenAI-compat provider streams ``reasoning_content`` /
    ``reasoning`` deltas; ClaudeCodeBrain emits them from the CLI's
    ``--include-partial-messages`` ``thinking_delta`` frames. The executor
    coalesces these into ``thinking`` task events on stream surfaces only."""
    thinking: str


StreamEvent = (
    ToolUseEvent
    | TextEvent
    | TextDeltaEvent
    | ResultEvent
    | ContextManagementEvent
    | TaskNotificationEvent
    | SteerEvent
    | ToolEndEvent
    | ToolProgressEvent
    | ThinkingEvent
    | ThinkingDeltaEvent
    | RequestUsageEvent
    | RateLimitEvent
    | InitEvent
)


def make_stream_parser() -> Callable[[str], StreamEvent | None]:
    """Create a stateful stream parser that deduplicates assistant events.

    Claude Code's stream-json reuses the same message ID across multiple
    emissions within a turn (each tool call gets its own line with the same
    message.id). Dedup therefore tracks individual content block IDs
    (tool_use id) and text content hashes to avoid duplicates from
    context-management replays (ISSUE-024) while preserving distinct
    tool calls within the same message.
    """
    seen_block_ids: set[str] = set()

    def parse(line: str) -> StreamEvent | None:
        return parse_stream_line(line, _seen=seen_block_ids)

    return parse


# SQLite binds INTEGER as signed 64-bit; mirrors `istota.usage.telemetry`'s own bound.
_SQLITE_INT_MIN = -(2**63)
_SQLITE_INT_MAX = 2**63 - 1


def _is_compaction(cm) -> bool:
    """Whether a ``context_management`` payload records an actual compaction.

    Keyed on the payload's *content*, not on the key being present, and the
    asymmetry is why. A request marked compacted is excluded from the context
    measures, so if the CLI turns out to attach this key to every
    ``message_delta`` while context management is merely enabled, a presence
    test would divert every request and report NULL context and zero requests
    for the whole run. Reading the content instead fails the other way: the
    worst case is that one replay is counted as a real request, which moves a
    count by one rather than emptying three columns.

    An empty ``applied_edits`` means nothing was compacted.
    """
    if not isinstance(cm, dict):
        return False
    edits = cm.get("applied_edits")
    if isinstance(edits, list):
        return bool(edits)
    # An unfamiliar shape — any non-empty payload counts.
    return bool(cm)


def _usage_int(usage: dict, key: str) -> int:
    """One usage field as a non-negative int, tolerating anything else.

    The frames are not a contract we control, and this value ends up in a
    dataclass the brain's return path builds — a retyped field must yield a zero
    here, not an exception three layers up. `bool` is excluded because it is an
    `int` subclass and `True` would read as a token count of 1.
    """
    value = usage.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    try:
        as_int = int(value)
    except (ValueError, OverflowError):
        return 0
    # Same signed-64-bit bound `istota.usage.telemetry._int` applies. Without it a nonsense
    # magnitude survives here and is rejected downstream, which turns an
    # unmeasurable context into a *measured* zero — and zero is the one value the
    # context columns must never hold, since NULL is what marks them unmeasured.
    if not _SQLITE_INT_MIN <= as_int <= _SQLITE_INT_MAX:
        return 0
    return max(0, as_int)


def _init_event(data: dict) -> InitEvent | None:
    tools = data.get("tools")
    if not isinstance(tools, list):
        return None
    raw_servers = data.get("mcp_servers") or []
    if not isinstance(raw_servers, list):
        # Not a shape the CLI emits; kept as an entry so a check fails on it.
        raw_servers = [raw_servers]
    servers = []
    for entry in raw_servers:
        if isinstance(entry, dict):
            servers.append((str(entry.get("name", "")), str(entry.get("status", ""))))
        else:
            servers.append((str(entry), ""))
    return InitEvent(
        tools=tuple(str(name) for name in tools),
        mcp_servers=tuple(servers),
    )


def make_tool_observer(observer: "ToolObserver") -> Callable[[str], None]:
    """Reports the tool calls and results of one CLI stream, line by line, to
    ``observer``. A result names only its call's id, so the names are kept here."""
    names: dict[str, str] = {}

    def observe(line: str) -> None:
        if '"tool_use"' not in line and '"tool_result"' not in line:
            return
        try:
            frame = json.loads(line)
            if frame.get("type") not in ("assistant", "user"):
                return
            blocks = [b for b in frame["message"]["content"] if isinstance(b, dict)]
            for block in blocks:
                if block.get("type") == "tool_use":
                    name = canonical_tool_name(block.get("name", ""))
                    names[block.get("id", "")] = name
                    observer.called(name, block.get("input"))
                elif block.get("type") == "tool_result":
                    content = block.get("content") or ""
                    if not isinstance(content, str):
                        content = "\n".join(
                            part.get("text", "") for part in content if part.get("type") == "text")
                    observer.returned(names.get(block.get("tool_use_id", ""), ""), content)
        except Exception:
            logger.debug("tool observer failed", exc_info=True)

    return observe


def parse_stream_line(
    line: str, *, _seen: set[str] | None = None,
) -> StreamEvent | None:
    """
    Parse a single line of stream-json output into a StreamEvent.

    Returns None for lines that don't map to a user-visible event
    (system init, user tool results, etc.).

    Pass ``_seen`` (a set of block/content IDs) for deduplication across
    calls.  Use ``make_stream_parser()`` for a convenient stateful wrapper.
    """
    line = line.strip()
    if not line:
        return None

    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        logger.debug("Skipping non-JSON stream line: %s", line[:100])
        return None

    event_type = data.get("type")

    if event_type == "system" and data.get("subtype") == "init":
        return _init_event(data)

    if event_type == "result":
        success = data.get("subtype") == "success"
        text = data.get("result", "")
        return ResultEvent(success=success, text=text, raw=data)

    if (event_type == "user" and data.get("parent_tool_use_id") is None
            and not data.get("isReplay")):
        message = data.get("message")
        content = message.get("content", []) if isinstance(message, dict) else []
        if isinstance(content, str):
            texts = [content]
        elif isinstance(content, list):
            texts = [block.get("text", "") for block in content
                     if isinstance(block, dict) and block.get("type") == "text"]
        else:
            texts = []
        for text in texts:
            if not isinstance(text, str):
                continue
            text = text.strip()
            direct = text.startswith("<task-notification>")
            wrapped = (text.startswith("<system-reminder>")
                       and text.endswith("</system-reminder>")
                       and "<task-notification>" in text)
            if (direct or wrapped) and "</task-notification>" in text:
                return TaskNotificationEvent()
        return None

    if event_type == "rate_limit_event":
        info = data.get("rate_limit_info")
        return RateLimitEvent(info=info if isinstance(info, dict) else {})

    # Partial-message frames (--include-partial-messages). These wrap the raw
    # Anthropic SSE events under ``event`` and carry the answer/thinking text
    # token-by-token *before* the whole ``assistant`` block lands. We surface
    # only the content deltas as TextDelta/ThinkingDelta so a stream surface
    # (web/repl) can render the final response live instead of all-at-once; the
    # later whole-block TextEvent/ThinkingEvent is deduped against these by the
    # executor (it alone knows the surface). All other partial frames
    # (message_start/_stop, content_block_start/_stop, tool-input deltas) map to
    # no user-visible event. `message_delta` is the one exception: it carries the
    # final usage for one API request and yields a RequestUsageEvent, which the
    # brain consumes for accounting and never forwards to a surface.
    if event_type == "stream_event":
        inner = data.get("event", {})
        inner_type = inner.get("type")
        if inner_type == "content_block_delta":
            delta = inner.get("delta", {})
            delta_type = delta.get("type")
            if delta_type == "text_delta":
                text = delta.get("text", "")
                if text:
                    return TextDeltaEvent(text=text)
            elif delta_type == "thinking_delta":
                thinking = delta.get("thinking", "")
                if thinking:
                    return ThinkingDeltaEvent(thinking=thinking)
        elif inner_type == "message_delta":
            # Deliberately not `message_start`, whose output_tokens is a partial
            # (3 on the capture, against a real 119).
            usage = inner.get("usage")
            if isinstance(usage, dict):
                return RequestUsageEvent(
                    prompt_tokens=(
                        _usage_int(usage, "input_tokens")
                        + _usage_int(usage, "cache_read_input_tokens")
                        + _usage_int(usage, "cache_creation_input_tokens")
                    ),
                    output_tokens=_usage_int(usage, "output_tokens"),
                    model=str(data.get("model") or ""),
                    # On the wrapper: null for the main agent, set for a
                    # `Task` sub-agent's requests.
                    is_subagent=data.get("parent_tool_use_id") is not None,
                    compacted=_is_compaction(inner.get("context_management")),
                )
        return None

    if event_type == "assistant":
        message = data.get("message", {})

        # Context-management events re-emit the most recent assistant
        # response with a new message ID (ISSUE-024).  Emit a marker so
        # downstream code can segment by CM boundaries (ISSUE-026).
        if message.get("context_management") is not None:
            return ContextManagementEvent()

        content_blocks = message.get("content", [])

        tool_events = []
        text_parts = []
        thinking_parts = []

        for block in content_blocks:
            block_type = block.get("type")

            if block_type == "tool_use":
                # Dedup by tool_use block ID (unique per invocation)
                block_id = block.get("id", "")
                if _seen is not None and block_id:
                    if block_id in _seen:
                        continue
                    _seen.add(block_id)
                name = canonical_tool_name(block.get("name", ""))
                input_data = block.get("input", {})
                desc = _describe_tool_use(name, input_data)
                tool_events.append(
                    ToolUseEvent(
                        tool_name=name, description=desc, tool_call_id=block_id,
                        invocation=_tool_invocation(name, input_data) or "",
                        lone_relay_ask=_lone_relay_ask(name, input_data),
                        lone_secret_link=_lone_secret_link(name, input_data),
                    )
                )

            elif block_type == "text":
                text = block.get("text", "").strip()
                if not text:
                    continue
                # Dedup text blocks by message_id + content hash
                if _seen is not None:
                    msg_id = message.get("id", "")
                    text_key = f"text:{msg_id}:{hash(text)}"
                    if text_key in _seen:
                        continue
                    _seen.add(text_key)
                text_parts.append(text)

            elif block_type == "thinking":
                # Extended-thinking block. Arrives as a whole snapshot per block;
                # dedup by message_id + content hash to drop CM replays, mirroring
                # the text-dedup above (ISSUE-024).
                think = block.get("thinking", "").strip()
                if not think:
                    continue
                if _seen is not None:
                    msg_id = message.get("id", "")
                    think_key = f"think:{msg_id}:{hash(think)}"
                    if think_key in _seen:
                        continue
                    _seen.add(think_key)
                thinking_parts.append(think)

        # Single event per line, in priority order: a tool call is the most
        # informative, then answer/narration text, then (only when a line carries
        # thinking alone) the reasoning. A rare combined thinking+text line still
        # prefers text — acceptable for v1, since the CLI emits thinking on its
        # own block/line in practice.
        if tool_events:
            return replace(
                tool_events[0], frame_tools=tuple(e.tool_name for e in tool_events),
            )

        if text_parts:
            return TextEvent(text="\n".join(text_parts))

        if thinking_parts:
            return ThinkingEvent(text="\n".join(thinking_parts))

    return None
