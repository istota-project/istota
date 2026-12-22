"""Context compaction for long native-brain sessions.

Compaction runs inside the loop's ``prepare_next_turn`` hook, at a clean turn
boundary — not wrapped around the loop. The session layer checks token usage
after each turn, and when the context approaches the model's window it replaces a
prefix of old messages with a single structured summary, keeping the recent tail
intact.

Key decisions:
- Incremental summaries: an existing summary is *updated* (preserve, add, move
  In Progress → Done) rather than regenerated, so context survives many cycles.
- Two-stage token estimation: real ``Usage`` from the last good assistant message
  plus a chars/4 heuristic for anything after it.
- Never cut at a tool_result — it must follow its tool_call.
- File-operation tracking across cycles: ``CompactionDetails`` (read / modified
  files) is carried forward so the model keeps awareness of files touched early.
- Compaction failure never crashes the loop, and never cuts: ``compact_messages``
  reports it as ``CompactionOutcome.ok`` false, and both callers leave the
  context as it was.
- Everything here operates on ``ctx.messages`` and nothing else. Istota's
  standing instructions — identity, emissaries, persona, tool descriptions,
  skill inventory, rules — are the *system* half and live in
  ``AgentContext.system_prompt``, which no function in this module is handed.
  They used to be the head of the first user message, which is the first thing
  ``find_cut_point`` drops (ISSUE-375). What is left in ``messages`` is task
  material the structured summary is designed to carry forward.
  The two cut paths keep that property differently, and only one of them keeps
  it structurally. The proactive path hands back a message list
  (``PrepareNextTurnResult``) and never names the system prompt at all. The
  reactive overflow path rebuilds the whole context in
  ``native._build_recovery_context``, where the system half survives because it
  is passed in and passed on — a line that can be deleted. Both are pinned by
  ``tests/native/test_session_compaction.py::TestTheSystemHalfSurvivesACut``.

Prior art: Pi's compact() (compaction.ts) — cut-point detection, incremental
summaries, file-operation tracking, structured prompt format.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace

from istota.llm.tokens import estimate_tokens
from istota.llm.types import (
    AssistantMessage,
    ImageContent,
    TextContent,
    ThinkingContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    string_argument,
)

from .messages import CompactionDetails, CompactionSummaryMessage

logger = logging.getLogger("istota.session.compaction")

# Per tool result in the summary input, head and tail (pi does the same).
_SUMMARY_TOOL_RESULT_CHARS = 2000


@dataclass
class CompactionOutcome:
    """What one ``compact_messages`` call produced.

    ``ok`` false means no usable summary: ``summary`` is then the previous one
    (or ``""``) and must not stand in for the messages a cut would drop.
    """

    summary: str
    details: CompactionDetails
    usage: Usage
    ok: bool
    error: str | None = None

# Anthropic-sized constants, the ceilings for the window-relative derivations.
_RESERVE_CEILING = 16384
_KEEP_RECENT_CEILING = 20000
_BACKGROUND_CEILING = 32768


def derive_reserve_tokens(context_window: int, output_cap: int = 0) -> int:
    """Reserve headroom scaled to the window (NB-14), never below ``output_cap``.

    A quarter of the window up to 16384, so an 8k local model reserves 2k.
    ``output_cap`` is what each request asks for: a smaller reserve would let a
    request ask for more output than the window has left.
    """
    return max(1, min(_RESERVE_CEILING, context_window // 4), output_cap)


def derive_keep_recent_tokens(context_window: int) -> int:
    """Recent-tail budget scaled to the window (NB-14).

    Half the window, capped at the legacy 20000. Always leaves room below the
    window (half < three-quarters) so compaction can actually shrink the context
    on a small-window model.
    """
    return max(1, min(_KEEP_RECENT_CEILING, context_window // 2))


def derive_background_tokens(context_window: int) -> int:
    """How far below the blocking threshold a background summary starts.

    An eighth of the window, capped at 32768, floored at 1. The background
    threshold is ``window - reserve - background_tokens``.
    """
    return max(1, min(_BACKGROUND_CEILING, context_window // 8))


_SUMMARY_ALLOWANCE_CEILING = 4096
# chars/4 undercounts dense content (hex, base64, minified code, non-Latin
# text) by a factor of two or three; past this a measurement is more likely
# to be noise than density.
_DENSITY_CEILING = 4.0


def derive_summary_allowance_tokens(context_window: int) -> int:
    """Room held for a first summary, before there is one to measure.

    An eighth of the window, capped at 4096, floored at 1.
    """
    return max(1, min(_SUMMARY_ALLOWANCE_CEILING, context_window // 8))


def request_tokens(usage: Usage) -> int:
    """The prompt side of one reported turn: everything the request sent."""
    return max(0, usage.total_tokens - usage.output_tokens)


def fixed_prefix_ceiling(system_prompt: str, tools: list | None) -> int:
    """The most the system prompt and tool schemas can plausibly cost.

    Their chars/4 estimate at ``_DENSITY_CEILING``. Bounds a measurement that
    would otherwise charge a dense first message to the prefix.
    """
    chars = len(system_prompt or "")
    for tool in tools or []:
        schema = getattr(tool, "schema", tool)
        chars += len(getattr(schema, "name", "")) + len(getattr(schema, "description", ""))
        chars += len(repr(getattr(schema, "parameters", [])))
    return int(chars // 4 * _DENSITY_CEILING)


def measure_fixed_prefix(messages: list, ceiling: int | None = None) -> int | None:
    """Tokens of the part of every request no cut can free (ISSUE-1321).

    The system prompt and the tool schemas go out with every request and
    compaction only ever cuts messages. Measured off the first assistant turn
    that reported usage: its request tokens less a chars/4 estimate of the
    messages that request carried. A first message denser than chars/4 (code,
    non-Latin text, an image costing more than its flat estimate) shows up as
    prefix, so ``ceiling`` bounds the result. Only meaningful before the first
    cut, when the messages ahead of that turn are the ones it was sent.
    ``None`` when no turn has reported usage yet.
    """
    for i, msg in enumerate(messages):
        if isinstance(msg, AssistantMessage) and not msg.failed:
            sent = request_tokens(msg.usage)
            if sent <= 0:
                continue
            carried = sum(_msg_tokens(m) for m in messages[:i])
            measured = max(0, sent - carried)
            return measured if ceiling is None else min(measured, ceiling)
    return None


def measure_token_density(messages: list, prefix: int) -> float:
    """Real tokens per chars/4 token for the messages, from the last report.

    The newest assistant turn with usage reported what its request cost; less
    the fixed prefix, that is what the messages ahead of it really cost.
    Floored at 1.0, so a sparse conversation never shrinks an estimate, and
    capped at ``_DENSITY_CEILING``.
    """
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, AssistantMessage) and not msg.failed:
            sent = request_tokens(msg.usage)
            if sent <= 0:
                continue
            estimated = sum(_msg_tokens(m) for m in messages[:i])
            real = sent - prefix
            if estimated <= 0 or real <= 0:
                return 1.0
            return min(_DENSITY_CEILING, max(1.0, real / estimated))
    return 1.0


def summary_allowance_tokens(previous_summary: str | None, context_window: int) -> int:
    """Room to hold for the summary a cut will place.

    An update carries every earlier entry forward and adds the new ones, so it
    is held at the previous summary plus a quarter.
    """
    floor = derive_summary_allowance_tokens(context_window)
    if not previous_summary:
        return floor
    previous = max(1, len(previous_summary) // 4)
    return max(floor, previous + previous // 4)


def fit_keep_recent_tokens(
    *,
    threshold: int,
    prefix: int,
    summary_tokens: int,
    keep_recent_tokens: int,
    density: float = 1.0,
) -> int:
    """The kept-tail budget, in chars/4 tokens, that lands a cut below ``threshold``.

    ``keep_recent_tokens`` shrunk until prefix + summary + tail fits; 0 when
    not even an empty tail does, and a proactive cut can then never get the
    context under the threshold.
    """
    room = threshold - prefix - summary_tokens
    if room <= 0:
        return 0
    return max(0, min(keep_recent_tokens, int(room / max(density, 1.0))))


def projected_tokens_after_cut(
    kept: list, *, prefix: int, summary_tokens: int, density: float = 1.0
) -> int:
    """What the next request would cost if ``kept`` followed a new summary."""
    tail = sum(_msg_tokens(m) for m in kept)
    return prefix + summary_tokens + int(tail * max(density, 1.0))


def fit_cut_point(
    messages: list,
    cut: int,
    *,
    threshold: int,
    prefix: int,
    summary_tokens: int,
    density: float = 1.0,
    pin=None,
) -> int:
    """``cut`` moved forward until the kept tail lands below ``threshold``.

    ``find_cut_point`` keeps the message that crosses its budget, so a tail
    fitted to the room can still overshoot by one message. This drops whole
    messages from the front of the tail instead, never starting it on a
    tool_result, and keeps at least the newest message. ``pin`` is the image
    pin placed beside the summary, counted when given. Returns 0 when no cut
    lands below the threshold, so a summary would buy nothing.
    """
    if cut <= 0:
        return 0
    held = summary_tokens + (_msg_tokens(pin) if pin is not None else 0)
    for i in range(cut, len(messages)):
        if isinstance(messages[i], ToolResultMessage):
            continue
        landing = projected_tokens_after_cut(
            messages[i:], prefix=prefix, summary_tokens=held, density=density
        )
        if landing < threshold:
            return i
    return 0


def _msg_tokens(m) -> int:
    """Estimate one message's tokens, including a CompactionSummaryMessage.

    The bundled ``estimate_tokens`` only counts messages with ``.content``; a
    ``CompactionSummaryMessage`` (which renders as a real user-role message)
    has ``.summary`` instead, so without this it estimated 0 tokens and later
    compactions fired late (NB-14).
    """
    if isinstance(m, CompactionSummaryMessage):
        return max(1, len(m.summary) // 4)
    if hasattr(m, "content"):
        return estimate_tokens(m)
    return 0


def should_compact(
    context_tokens: int,
    context_window: int,
    reserve_tokens: int = 16384,
) -> bool:
    """True when the context is within ``reserve_tokens`` of the window."""
    return context_tokens > context_window - reserve_tokens


def estimate_context_tokens(messages: list) -> tuple[int, int | None]:
    """Two-stage estimate: real usage from the last good assistant turn + tail.

    Returns ``(total_estimate, last_usage_index)``. Walks back to the most recent
    assistant message whose stop_reason is not error/aborted, takes its reported
    ``total_tokens``, and adds a chars/4 estimate for everything after it. Falls
    back to a pure heuristic when no usable usage is present.
    """
    last_usage_idx: int | None = None
    last_usage_tokens = 0

    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, AssistantMessage):
            if not msg.failed and msg.usage.total_tokens > 0:
                last_usage_idx = i
                last_usage_tokens = msg.usage.total_tokens
                break

    if last_usage_idx is None:
        total = sum(_msg_tokens(m) for m in messages)
        return total, None

    trailing = sum(_msg_tokens(m) for m in messages[last_usage_idx + 1 :])
    return last_usage_tokens + trailing, last_usage_idx


def find_cut_point(messages: list, keep_recent_tokens: int = 20000) -> int:
    """Index splitting compacted prefix (``[:cut]``) from kept tail (``[cut:]``).

    Walks back from the newest, accumulating token estimates until
    ``keep_recent_tokens`` is reached; the boundary message and everything older
    are compacted. The cut never lands on a tool_result (it would strand the
    result from its call) — it advances forward past any leading tool_results.
    The newest message is always kept, even if it alone exceeds the budget
    (we don't cut mid-turn).

    Returns 0 when everything fits (nothing to compact).
    """
    if not messages:
        return 0

    accumulated = 0
    cut_idx = 0
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        accumulated += _msg_tokens(msg)
        if accumulated >= keep_recent_tokens:
            # Keep message ``i`` and everything newer; compact the rest.
            cut_idx = i
            break

    if cut_idx == 0:
        return 0

    # Never start the kept tail on a tool_result — it would strand the result
    # from its owning tool_call. Prefer advancing forward so both the call and
    # the result land in the compacted prefix.
    advanced = cut_idx
    while advanced < len(messages) and isinstance(messages[advanced], ToolResultMessage):
        advanced += 1
    if advanced < len(messages):
        return advanced

    # Advancing ran off the end: the would-be tail was *only* trailing
    # tool_results (e.g. the newest turn is Assistant+ToolResult and the budget
    # grabbed just the result). Back up instead so the owning assistant message
    # is kept and the tail never begins with an orphaned result. (The old code
    # clamped forward to len-1, which landed the cut back on a tool_result and
    # silently lost it.)
    back = cut_idx
    while back > 0 and isinstance(messages[back], ToolResultMessage):
        back -= 1
    return back


def strip_reasoning(messages: list) -> list:
    """``messages`` with every ``ThinkingContent`` taken out of assistant turns.

    For a kept tail whose provider binds reasoning to the conversation prefix
    (Anthropic's signed thinking): once a cut rewrites that prefix, a kept block
    is refused. An assistant turn left with no content stays, since the wire
    converter drops it. Pure: a changed message is a copy, the rest pass through.
    """
    out: list = []
    for m in messages:
        if isinstance(m, AssistantMessage) and any(
            isinstance(block, ThinkingContent) for block in m.content
        ):
            kept = [block for block in m.content if not isinstance(block, ThinkingContent)]
            out.append(replace(m, content=kept))
        else:
            out.append(m)
    return out


def _extract_file_operations(messages: list) -> dict[str, list[str]]:
    """Pull read / modified file paths from tool calls in the compacted prefix."""
    read: list[str] = []
    modified: list[str] = []
    for msg in messages:
        if not isinstance(msg, AssistantMessage):
            continue
        for call in msg.tool_calls:
            path = string_argument(call.arguments, "file_path", "path")
            if not path:
                continue
            if call.name in ("Write", "Edit", "MultiEdit"):
                modified.append(path)
            elif call.name in ("Read", "Grep", "Glob"):
                read.append(path)
    return {"read": read, "modified": modified}


def _format_file_operations(details: CompactionDetails) -> str:
    parts = []
    if details.read_files:
        parts.append("Files read: " + ", ".join(details.read_files))
    if details.modified_files:
        parts.append("Files modified: " + ", ".join(details.modified_files))
    if not parts:
        return ""
    return "Files touched this session:\n" + "\n".join(parts) + "\n\n"


def _image_loss_notice(block: ImageContent) -> str:
    """What the summarizer is told about an image block being cut.

    An ``ImageContent`` matched neither serializer branch, so the summary never
    recorded that an image had been in the conversation at all — and the model
    went on answering from a picture it could no longer see, which is the exact
    confident-blind failure this pipeline exists to prevent, reached through
    compaction instead of through a retry. The base64 payload is deliberately
    not rendered: the summary is a prompt, and the bytes are what the cut is
    shedding.
    """
    return f"[image {block.display_name or 'attachment'} — no longer in context]"


def find_image_message(messages: list):
    """The first ``UserMessage`` in ``messages`` carrying image blocks, or None.

    Used by the compaction assembly to pin the task's own attachments across the
    cut. Restricted to ``UserMessage`` on purpose: a ``ToolResultMessage`` can
    carry images too, and hoisting one to the head of the compacted list would
    strand it from the ``tool_call`` it answers and 400 the next request.
    """
    for msg in messages:
        if isinstance(msg, UserMessage) and any(
            isinstance(c, ImageContent) for c in msg.content
        ):
            return msg
    return None


# What the carried-over blocks are introduced as. The pin is deliberately *not*
# the original message: that one is the task's user half (retrieved memory,
# conversation history, the request and its attachments), and pinning the whole
# thing would make the largest text in the conversation the one piece
# compaction can never reclaim — while the summary is already the mechanism for
# carrying that text forward in reduced form. Istota's standing instructions
# are no longer in it to lose: they are the system half, which lives in
# `AgentContext.system_prompt` and is handed to no function in this module
# (ISSUE-375; see the header for how each cut path keeps that).
_PIN_LABEL = "[Images attached to this task, carried across compaction]"

# The pin only works because it is small next to the tail budget the cut is
# working with. `find_cut_point` walks back from the newest and returns 0 when
# it does not reach `keep_recent_tokens` before index 0 — so a pin large enough
# to swallow that budget on its own turns compaction into a permanent no-op and
# the request goes out over-window. At most half the budget, so there is always
# room for the cut to land somewhere useful.
_PIN_TOKEN_SHARE = 2


def plan_image_pin(to_compact: list, keep_recent_tokens: int = 0):
    """Decide what survives a cut and what the summarizer is told about it.

    Returns ``(pin, summary_input)``.

    ``pin`` is a small ``UserMessage`` holding a label and the image blocks of
    the first image-bearing user message in the prefix — or ``None`` when there
    is nothing to pin, or when the blocks are too large a share of
    ``keep_recent_tokens`` to carry without wedging the cut (see
    ``_PIN_TOKEN_SHARE``). A caller passing ``0`` asks for no size check.

    ``summary_input`` is ``to_compact`` with exactly those blocks removed, and
    it is why the two halves cannot contradict each other: the loss notice is
    written by ``_serialize_for_summary`` over whatever it is handed, so
    leaving the pinned blocks in would tell the summarizer an image was gone at
    the very moment it is being carried over — and that summary text is durable,
    updated forward on every later cycle. The message's *text* is not removed:
    that really is being reclaimed, and it belongs in the summary.
    """
    source = find_image_message(to_compact)
    if source is None:
        return None, to_compact

    blocks = [c for c in source.content if isinstance(c, ImageContent)]
    pin = UserMessage(content=[TextContent(text=_PIN_LABEL), *blocks])
    pin_tokens = _msg_tokens(pin)
    if keep_recent_tokens > 0 and pin_tokens * _PIN_TOKEN_SHARE > keep_recent_tokens:
        logger.info(
            "compaction: not pinning %d image block(s) (~%d tokens) against a "
            "%d-token recent budget; the summary's loss notice carries it instead",
            len(blocks), pin_tokens, keep_recent_tokens,
        )
        return None, to_compact

    summary_input = [
        UserMessage(
            role=source.role,
            content=[c for c in source.content if not isinstance(c, ImageContent)],
            timestamp=source.timestamp,
        )
        if msg is source
        else msg
        for msg in to_compact
    ]
    return pin, summary_input


def _cap_tool_result(text: str) -> str:
    """Head and tail of one tool result, at most ``_SUMMARY_TOOL_RESULT_CHARS``.

    Applied per result, before ``_truncate_middle`` caps the whole prompt, so
    one giant output cannot push every other turn out of the summary input.
    """
    if len(text) <= _SUMMARY_TOOL_RESULT_CHARS:
        return text
    keep = _SUMMARY_TOOL_RESULT_CHARS // 2
    elided = len(text) - 2 * keep
    return f"{text[:keep]}\n… [{elided} chars of tool output elided] …\n{text[-keep:]}"


def _serialize_for_summary(llm_messages: list, cap_tool_results: bool = True) -> str:
    """Render LLM messages to plain text for the summary prompt.

    ``cap_tool_results`` applies ``_cap_tool_result`` to each tool result.
    Reasoning (``ThinkingContent``) is left out: it matches no branch below,
    and that is deliberate rather than an omission.
    """
    lines: list[str] = []
    for msg in llm_messages:
        role = getattr(msg, "role", "?")
        if isinstance(msg, ToolResultMessage):
            text = "\n".join(
                _image_loss_notice(c) if isinstance(c, ImageContent)
                else getattr(c, "text", "")
                for c in msg.content
            )
            if cap_tool_results:
                text = _cap_tool_result(text)
            lines.append(f"[tool_result {msg.tool_name}]\n{text}")
            continue
        text_parts = []
        for c in getattr(msg, "content", []):
            if isinstance(c, TextContent):
                text_parts.append(c.text)
            elif isinstance(c, ImageContent):
                text_parts.append(_image_loss_notice(c))
            elif getattr(c, "type", "") == "tool_call":
                text_parts.append(f"[tool_call {c.name} {c.arguments}]")
        lines.append(f"{role}: {' '.join(p for p in text_parts if p)}")
    return "\n\n".join(lines)


_STRUCTURE = (
    "## Goal\nWhat the task is trying to accomplish.\n\n"
    "## Constraints\nRules, limits, or requirements that bound the work.\n\n"
    "## Progress\n- Done: completed items\n- In Progress: current items\n\n"
    "## Collected Results\nThe intermediate results the task needs for its answer "
    "(values read, facts found, partial answers, items collected from each "
    "source), copied verbatim and labelled with where each came from. The task "
    "cannot read the conversation again, so a result left out here is lost. "
    "Leave out filler and content that does not bear on the task.\n\n"
    "## Key Decisions\nDecisions made and alternatives rejected (with reasons).\n\n"
    "## Next Steps\nWhat remains to be done.\n\n"
    "## Critical Context\nAnything the model must remember to continue correctly "
    "(variable names, file paths, error messages, user preferences stated during "
    "the session).\n\n"
)


class SummaryCallError(RuntimeError):
    """The summary call failed; ``usage`` is whatever the endpoint reported."""

    def __init__(self, message: str, usage: Usage):
        super().__init__(message)
        self.usage = usage


async def _complete_simple(
    provider, model: str, prompt: str, max_tokens: int = 16384
) -> tuple[str, Usage, str]:
    """Run a single text completion through ``provider``: ``(text, usage, stop_reason)``.

    The summary is a one-off prompt, so it asks for no cache breakpoints: a
    cache write here is paid at the write premium and never read back.
    """
    from istota.llm.provider import StreamDone, StreamError, TextDelta

    text_parts: list[str] = []
    final_text = ""
    usage = Usage()
    stop_reason = ""
    async for event in provider.stream(
        "",
        [UserMessage(content=[TextContent(text=prompt)])],
        [],
        model=model,
        max_tokens=max_tokens,
        prompt_caching=False,
    ):
        if isinstance(event, TextDelta):
            text_parts.append(event.text)
        elif isinstance(event, StreamDone):
            final_text = event.message.text
            usage = event.message.usage
            stop_reason = event.message.stop_reason
            break
        elif isinstance(event, StreamError):
            raise SummaryCallError(
                event.message.error_message or "compaction stream error",
                event.message.usage,
            )
    return final_text or "".join(text_parts), usage, stop_reason


def _truncate_middle(text: str, max_chars: int) -> str:
    """Keep the head and tail of ``text``, eliding the middle to fit ``max_chars``.

    The summarization request must itself fit the model window — serializing a
    whole overflowing prefix into one prompt would overflow the summary call and
    yield an empty summary (NB-10). Head+tail preserves the task goal (early) and
    the most recent progress (late); the elided middle is what a summary
    compresses most anyway.
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    keep = max_chars // 2
    head = text[:keep]
    tail = text[-keep:]
    elided = len(text) - 2 * keep
    return f"{head}\n\n… [{elided} chars elided to fit the summarization window] …\n\n{tail}"


async def compact_messages(
    messages_to_compact: list,
    previous_summary: str | None,
    previous_details: CompactionDetails | None,
    provider,
    model: str,
    convert_to_llm,
    max_input_chars: int = 0,
    max_tokens: int = 16384,
) -> CompactionOutcome:
    """Generate (or update) a structured summary, tracking file operations.

    File-operation details are merged with the previous cycle's and carried
    forward. A failure never raises: it comes back with ``ok`` false, the
    previous summary unchanged in ``summary``, and the reason in ``error``. A
    caller must check ``ok`` before cutting anything (an empty or stale summary
    in place of the dropped turns is the defect this field exists to prevent).
    ``usage`` is the summary call's own spend, reported on failure too.

    ``max_input_chars`` (0 = unbounded) caps the serialized conversation and the
    previous summary together, so the summary request can't itself overflow the
    window.
    ``max_tokens`` is the output cap the summary call asks for.
    """
    new_ops = _extract_file_operations(messages_to_compact)
    merged_details = CompactionDetails(
        read_files=list(
            dict.fromkeys(
                (previous_details.read_files if previous_details else []) + new_ops["read"]
            )
        ),
        modified_files=list(
            dict.fromkeys(
                (previous_details.modified_files if previous_details else [])
                + new_ops["modified"]
            )
        ),
    )

    def _failed(error: str, usage: Usage) -> CompactionOutcome:
        return CompactionOutcome(
            summary=previous_summary or "",
            details=merged_details,
            usage=usage,
            ok=False,
            error=error,
        )

    try:
        llm_messages = convert_to_llm(messages_to_compact)
        # Results stay whole when everything fits: a cap would cut the value
        # in the middle of a file read, the result the summary must carry
        # (ISSUE-846). Over budget, the cap stops one output crowding out the rest.
        conversation_text = _serialize_for_summary(llm_messages, cap_tool_results=False)
        # The previous summary rides in the same prompt, so it spends the budget
        # too. New turns keep at least a quarter: they are what is being cut.
        budget = max(max_input_chars // 4, max_input_chars - len(previous_summary or ""))
        if max_input_chars > 0 and len(conversation_text) > budget:
            conversation_text = _serialize_for_summary(llm_messages)
            conversation_text = _truncate_middle(conversation_text, budget)
    except Exception as e:  # noqa: BLE001 — conversion must not crash compaction
        logger.warning("Compaction serialization failed: %s", e)
        return _failed(f"serialization failed: {e}", Usage())

    file_ops_text = (
        _format_file_operations(merged_details)
        if (merged_details.read_files or merged_details.modified_files)
        else ""
    )

    if previous_summary:
        prompt = (
            "You are updating a conversation summary. Below is the previous "
            "summary followed by new conversation content.\n\n"
            "Update the summary using this structure. Preserve existing entries, "
            "add new information, and move In Progress items to Done where "
            "applicable. Carry every Collected Results entry over and add the "
            "new ones; never drop a collected result, and replace an entry only "
            "when its source was read again:\n\n"
            f"{_STRUCTURE}"
            f"Previous summary:\n{previous_summary}\n\n"
            f"New conversation:\n{conversation_text}\n\n"
            f"{file_ops_text}"
            "Updated summary:"
        )
    else:
        prompt = (
            "Summarize this conversation using the following structure:\n\n"
            f"{_STRUCTURE}"
            f"{conversation_text}\n\n"
            f"{file_ops_text}"
            "Summary:"
        )

    try:
        summary, usage, stop_reason = await _complete_simple(
            provider, model, prompt, max_tokens
        )
    except SummaryCallError as e:
        logger.warning("Compaction summary failed: %s", e)
        return _failed(str(e), e.usage)
    except Exception as e:  # noqa: BLE001 — failed summary must not crash the loop
        logger.warning("Compaction summary failed: %s", e)
        return _failed(str(e) or type(e).__name__, Usage())
    if not summary.strip():
        logger.warning("Compaction summary came back empty")
        return _failed("the summary came back empty", usage)
    # A summary cut at the output cap has lost its later sections, and once it
    # replaces the turns nothing can restore them; pi rejects it the same way.
    if stop_reason == "max_tokens":
        logger.warning("Compaction summary hit the output token cap")
        return _failed("the summary hit the output token cap and is incomplete", usage)
    return CompactionOutcome(
        summary=summary, details=merged_details, usage=usage, ok=True, error=None
    )
