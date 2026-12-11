"""Message and tool types for the LLM provider layer.

Content blocks are frozen dataclasses — immutability prevents accidental
mutation during parallel tool execution. Message types are mutable because the
agent loop appends to ``content`` during streaming.
"""

import json
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(frozen=True)
class TextContent:
    type: Literal["text"] = "text"
    text: str = ""


@dataclass(frozen=True)
class ImageContent:
    type: Literal["image"] = "image"
    media_type: str = ""
    data: str = ""  # base64
    # Basename of the source attachment, for the surfaces that must name an
    # image without carrying its bytes — today the compaction summary's loss
    # notice, which is written when the block itself is about to be cut. Never
    # sent to a provider. Empty for a tool-produced image, which has no
    # filename of its own.
    display_name: str = ""


@dataclass(frozen=True)
class ToolCallContent:
    type: Literal["tool_call"] = "tool_call"
    id: str = ""
    name: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    # Set when the streamed arguments were not a JSON object; the loop answers
    # the call with it as an error result rather than running the tool.
    arguments_error: str | None = None


def decode_tool_arguments(text: str) -> tuple[dict[str, Any], str | None]:
    """A tool call's streamed arguments as an object, or ``{}`` and the error to report.

    The one rule for both assemblers (the provider's and the loop's fallback),
    matching ``ToolDispatcher.call``'s refusal of a non-object (ISSUE-1163).
    """
    if not text.strip():
        return {}, None
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return {}, "arguments are not valid JSON"
    if not isinstance(value, dict):
        return {}, "arguments must be an object"
    return value, None


def string_argument(arguments: dict[str, Any], *keys: str) -> str:
    """The first of ``keys`` whose value is a non-empty string, else ``""``.

    For readers that see a call's arguments as the model sent them, before
    preparation, where a value may be any JSON type (ISSUE-1163).
    """
    for key in keys:
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


@dataclass(frozen=True)
class ThinkingContent:
    type: Literal["thinking"] = "thinking"
    thinking: str = ""
    # The endpoint's structured reasoning (OpenRouter ``reasoning_details``),
    # coalesced, kept verbatim so it can be sent back on a later turn. Encrypted
    # items carry no readable text, so ``thinking`` can be empty beside them.
    details: list[dict] | None = None
    # Which delta field ``thinking`` was read from: ``reasoning_content``,
    # ``reasoning`` or ``reasoning_details``. Empty when unknown.
    source_field: str = ""


# ``[brain.native] reasoning_replay``: whether an assistant turn's reasoning is
# sent back. ``auto`` sends structured ``details`` only; ``on`` also sends plain
# reasoning under its ``source_field``; ``off`` sends none.
REASONING_REPLAY_MODES = ("auto", "on", "off")

# ``[brain.native] prompt_cache_ttl``: how long a ``cache_control`` breakpoint
# lives. ``5m`` is the endpoint default and writes the bare marker.
PROMPT_CACHE_TTLS = ("5m", "1h")

# ``[brain.native] strict_tool_schemas``: whether tool definitions go out with
# ``"strict": true``. ``auto`` follows the model's ``supports_structured_outputs``.
STRICT_TOOL_SCHEMA_MODES = ("off", "auto", "on")


Content = TextContent | ImageContent | ToolCallContent | ThinkingContent


@dataclass(frozen=True)
class Usage:
    # The whole prompt, cache reads included (OpenAI-compatible ``prompt_tokens``).
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Provider-reported cost in USD for this turn, when the endpoint returns it
    # (OpenRouter's ``usage.cost``). ``None`` means the provider reported no
    # cost, so telemetry falls back to catalog-price computation. Distinct from
    # ``0.0`` (a genuine free turn) — see ``session.usage.TaskUsage.add``.
    cost_usd: float | None = None

    @property
    def total_tokens(self) -> int:
        # Cache reads are already inside input_tokens; count them once.
        return (
            max(self.input_tokens, self.cache_read_tokens)
            + self.output_tokens
            + self.cache_write_tokens
        )


@dataclass
class UserMessage:
    role: Literal["user"] = "user"
    content: list[TextContent | ImageContent] = field(default_factory=list)
    timestamp: float = 0.0


@dataclass
class AssistantMessage:
    role: Literal["assistant"] = "assistant"
    content: list[Content] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    stop_reason: str = "end_turn"  # end_turn | tool_use | error | aborted | max_tokens
    error_message: str | None = None
    model: str = ""
    timestamp: float = 0.0

    @property
    def tool_calls(self) -> list[ToolCallContent]:
        return [c for c in self.content if isinstance(c, ToolCallContent)]

    @property
    def text(self) -> str:
        return "\n".join(c.text for c in self.content if isinstance(c, TextContent))

    @property
    def failed(self) -> bool:
        """An errored or aborted turn: a record of the failure, never sent back to a model."""
        return self.stop_reason in ("error", "aborted")


@dataclass
class ToolResultMessage:
    role: Literal["tool_result"] = "tool_result"
    tool_call_id: str = ""
    tool_name: str = ""
    content: list[TextContent | ImageContent] = field(default_factory=list)
    is_error: bool = False
    timestamp: float = 0.0


# The LLM layer's message type — what providers understand.
Message = UserMessage | AssistantMessage | ToolResultMessage


@dataclass(frozen=True)
class ToolParameter:
    name: str
    type: str  # "string", "integer", "boolean", "object", "array"
    description: str = ""
    required: bool = True
    enum: list[str] | None = None
    properties: "dict[str, ToolParameter] | None" = None
    # For ``type == "array"``: the element schema. Some strict providers
    # (notably Google Gemini via OpenRouter) reject an array parameter that
    # omits ``items`` entirely (``INVALID_ARGUMENT`` … ``items: missing
    # field``), so array params must declare this.
    items: "ToolParameter | None" = None


@dataclass(frozen=True)
class ToolSchema:
    name: str
    description: str
    parameters: list[ToolParameter] = field(default_factory=list)
