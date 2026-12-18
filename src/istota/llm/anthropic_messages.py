"""Anthropic Messages API provider (``POST {base}/v1/messages``).

The provider for an ``anthropic``-kind provider record. Anthropic's
OpenAI-compatible endpoint drops ``cache_control`` and ``reasoning_effort``
and reports no cache usage, so native reaches Claude over the Messages API
instead, which takes cache breakpoints, ``output_config.effort`` and adaptive
thinking. A sibling of ``OpenAICompatibleProvider`` rather than a mode of it:
the endpoint, the message shape and the event grammar all differ. The pieces
that do not differ are imported from ``openai_compat``: strict tool schemas,
the secret scrub and the no-vision note.

Per the provider contract, this never raises for API or transport failures.
"""

import logging

import httpx

from .openai_compat import (
    NO_VISION_TOOL_IMAGE_NOTE,
    scrub_secret,
    strict_tools_enabled,
    strictify_schema,
)
from .tool_json_schema import tool_parameters
from .types import (
    PROMPT_CACHE_TTLS,
    REASONING_REPLAY_MODES,
    STRICT_TOOL_SCHEMA_MODES,
    AssistantMessage,
    ImageContent,
    Message,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    ToolSchema,
)

logger = logging.getLogger("istota.llm.anthropic_messages")

# Under this version sampling parameters (`temperature`, `top_p`, `top_k`) are
# a 400 on every model; native sends none. `extra_headers` can pin another.
ANTHROPIC_VERSION = "2026-10-21"

# `ThinkingContent.source_field` of a thinking block this provider assembled.
# Only these are sent back to the Messages API.
ANTHROPIC_THINKING_SOURCE = "anthropic_thinking"

PREFILL_REFUSAL = "request ends on an assistant turn (prefill is not supported)"

_THINKING_BLOCK_TYPES = ("thinking", "redacted_thinking")


class PrefillRefused(ValueError):
    """The request would end on an assistant turn, which the API refuses."""


def _known_or_default(name: str, value: str, allowed: tuple[str, ...], default: str) -> str:
    if value in allowed:
        return value
    logger.warning("%s=%r is not one of %s; using '%s'", name, value, "/".join(allowed), default)
    return default


def _request_headers(api_key: str, extra_headers: dict[str, str] | None) -> httpx.Headers:
    headers = httpx.Headers(
        {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
    )
    # httpx.Headers replaces case-insensitively, so an operator's
    # `Anthropic-Version` displaces the pinned one rather than going out beside it.
    for name, value in (extra_headers or {}).items():
        headers[name] = value
    return headers


def _image_block(image: ImageContent) -> dict:
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": image.media_type, "data": image.data},
    }


def _user_blocks(msg: Message) -> list[dict]:
    blocks: list[dict] = []
    for c in msg.content:
        if isinstance(c, TextContent):
            if c.text:
                blocks.append({"type": "text", "text": c.text})
        elif isinstance(c, ImageContent):
            blocks.append(_image_block(c))
    return blocks


def _assistant_blocks(msg: AssistantMessage, replay_mode: str) -> list[dict]:
    replay = replay_mode in ("auto", "on")
    blocks: list[dict] = []
    for c in msg.content:
        if isinstance(c, ThinkingContent):
            if replay and c.source_field == ANTHROPIC_THINKING_SOURCE:
                for item in c.details or []:
                    if isinstance(item, dict):
                        blocks.append(dict(item))
        elif isinstance(c, TextContent):
            if c.text:
                blocks.append({"type": "text", "text": c.text})
        elif isinstance(c, ToolCallContent):
            blocks.append({"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments})
    return blocks


def _tool_result_block(msg: ToolResultMessage, render_tool_images: bool) -> dict:
    content: list[dict] = []
    for c in msg.content:
        if isinstance(c, TextContent) and c.text:
            content.append({"type": "text", "text": c.text})
        elif isinstance(c, ImageContent) and render_tool_images:
            content.append(_image_block(c))
    has_images = any(isinstance(c, ImageContent) for c in msg.content)
    if has_images and not render_tool_images:
        content.append({"type": "text", "text": NO_VISION_TOOL_IMAGE_NOTE})
    block: dict = {"type": "tool_result", "tool_use_id": msg.tool_call_id}
    if content:
        block["content"] = content
    if msg.is_error:
        block["is_error"] = True
    return block


def _is_cacheable(block: dict) -> bool:
    if block.get("type") in _THINKING_BLOCK_TYPES:
        return False
    return not (block.get("type") == "text" and not block.get("text"))


class AnthropicMessagesProvider:
    def __init__(
        self,
        api_key: str,
        base_url: str = "",
        timeout: float = 300.0,
        extra_headers: dict[str, str] | None = None,
        prompt_caching: bool = False,
        reasoning_replay: str = "auto",
        prompt_cache_ttl: str = "5m",
        strict_tool_schemas: str = "off",
        reasoning_effort: bool = True,
    ):
        self._api_key = api_key or ""
        self._base_url = base_url or ""
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            headers=_request_headers(self._api_key, extra_headers),
        )
        self._prompt_caching = bool(prompt_caching)
        self._reasoning_replay = _known_or_default(
            "reasoning_replay", reasoning_replay, REASONING_REPLAY_MODES, "auto"
        )
        self._prompt_cache_ttl = _known_or_default(
            "prompt_cache_ttl", prompt_cache_ttl, PROMPT_CACHE_TTLS, "5m"
        )
        self._strict_tool_schemas = _known_or_default(
            "strict_tool_schemas", strict_tool_schemas, STRICT_TOOL_SCHEMA_MODES, "off"
        )
        # `[providers.<id>.compat] reasoning_effort`, honoured as on the compat provider.
        self._reasoning_effort = bool(reasoning_effort)

    @property
    def prompt_caching(self) -> bool:
        """Whether requests carry ``cache_control`` breakpoints, resolved."""
        return self._prompt_caching

    @property
    def prompt_cache_ttl(self) -> str:
        """The breakpoint TTL (``5m``/``1h``), which also prices cache writes."""
        return self._prompt_cache_ttl

    @property
    def reasoning_replay(self) -> str:
        """Whether stored thinking blocks go back (``auto``/``on`` alike, or ``off``)."""
        return self._reasoning_replay

    @property
    def strict_tool_schemas(self) -> str:
        """Whether tool definitions go out strict (``off``/``auto``/``on``)."""
        return self._strict_tool_schemas

    @property
    def prompt_cache_key(self) -> bool:
        """Always ``False``: the Messages API has no ``prompt_cache_key``."""
        return False

    @property
    def wire_api(self) -> str:
        """Which wire API this provider speaks, for the session log's header."""
        return "messages"

    @property
    def reasoning_bound_to_prefix(self) -> bool:
        """True: a thinking block's signature is only valid under its prefix.

        Once compaction rewrites the prefix, a kept block is refused, so the
        brain strips thinking from a compaction's kept tail.
        """
        return True

    def scrub(self, text: str) -> str:
        """``text`` without this provider's key in it (`scrub_secret`)."""
        return scrub_secret(text, self._api_key)

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    def _build_request(
        self,
        system_prompt: str,
        messages: list[Message],
        tools: list[ToolSchema],
        model: str,
        max_tokens: int,
        reasoning_effort: str | None = None,
        render_tool_images: bool = False,
        prompt_caching: bool | None = None,
        reasoning_replay: str | None = None,
        cache_affinity_key: str | None = None,
        strict_tool_schemas: str | None = None,
        thinking: str | None = None,
    ) -> dict:
        """The Messages API body for one request.

        ``prompt_caching``, ``reasoning_replay`` and ``strict_tool_schemas``
        override the provider's own setting for this request; ``None`` keeps
        it. ``cache_affinity_key`` is taken and never sent. ``thinking`` is
        sent only as ``"adaptive"`` and only while replay is on. Raises
        ``PrefillRefused`` for a request ending on an assistant turn.
        """
        replay = self._reasoning_replay if reasoning_replay is None else reasoning_replay
        body: dict = {
            "model": model,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if system_prompt:
            body["system"] = [{"type": "text", "text": system_prompt}]
        body["messages"] = self._messages_to_wire(messages, replay, render_tool_images)

        if tools:
            strict_mode = (
                self._strict_tool_schemas if strict_tool_schemas is None else strict_tool_schemas
            )
            strict = strict_tools_enabled(strict_mode, model)
            body["tools"] = [self._tool_to_wire(t, strict) for t in tools]

        if thinking == "adaptive" and replay != "off":
            body["thinking"] = {"type": "adaptive"}

        # Sent as given: the brain has already clamped it to what the model
        # supports and mapped it through the model's `effort_map`.
        effort = (reasoning_effort or "").strip()
        if effort and self._reasoning_effort:
            body["output_config"] = {"effort": effort}

        caching = self._prompt_caching if prompt_caching is None else prompt_caching
        if caching:
            self._apply_cache_breakpoints(body, self._prompt_cache_ttl)
        return body

    @staticmethod
    def _messages_to_wire(
        messages: list[Message], replay_mode: str, render_tool_images: bool
    ) -> list[dict]:
        """istota's messages as Messages API turns.

        A message whose block list comes out empty is dropped. Consecutive
        user turns are merged into one with every ``tool_result`` first: the
        API wants results at the head of the turn after a ``tool_use``, and a
        steer or nudge can sit right after them.
        """
        turns: list[tuple[str, list[dict]]] = []
        for msg in messages:
            role = getattr(msg, "role", "user")
            if role == "assistant":
                turns.append(("assistant", _assistant_blocks(msg, replay_mode)))
            elif role == "tool_result":
                turns.append(("user", [_tool_result_block(msg, render_tool_images)]))
            else:
                turns.append(("user", _user_blocks(msg)))

        wire: list[dict] = []
        for role, blocks in turns:
            if not blocks:
                continue
            if role == "user" and wire and wire[-1]["role"] == "user":
                wire[-1]["content"].extend(blocks)
                continue
            wire.append({"role": role, "content": list(blocks)})

        for turn in wire:
            if turn["role"] != "user":
                continue
            results = [b for b in turn["content"] if b.get("type") == "tool_result"]
            others = [b for b in turn["content"] if b.get("type") != "tool_result"]
            turn["content"] = results + others

        if wire and wire[-1]["role"] == "assistant":
            raise PrefillRefused(PREFILL_REFUSAL)
        return wire

    @staticmethod
    def _apply_cache_breakpoints(body: dict, ttl: str = "5m") -> None:
        """Mark up to four ``cache_control`` breakpoints on ``body``, in place.

        The compat provider's policy in the Messages shapes: the last tool,
        the system block, the last cacheable block of the first user turn, and
        the last cacheable block of the last turn (the rolling breakpoint that
        gives cross-turn hits). Thinking blocks and empty text are never
        marked. Marking a block twice leaves one breakpoint. Every marker has
        the same TTL, so 1h entries can never follow 5m ones.
        """

        def marker() -> dict:
            cc = {"type": "ephemeral"}
            if ttl == "1h":
                cc["ttl"] = "1h"
            return cc

        def mark_last_cacheable(blocks: list) -> None:
            for block in reversed(blocks):
                if isinstance(block, dict) and _is_cacheable(block):
                    block["cache_control"] = marker()
                    return

        tools = body.get("tools")
        if tools:
            tools[-1]["cache_control"] = marker()

        system = body.get("system")
        if system:
            mark_last_cacheable(system)

        messages = body.get("messages") or []
        for msg in messages:
            if msg.get("role") == "user":
                mark_last_cacheable(msg.get("content") or [])
                break

        if messages:
            mark_last_cacheable(messages[-1].get("content") or [])

    @staticmethod
    def _tool_to_wire(tool: ToolSchema, strict: bool = False) -> dict:
        schema = tool_parameters(tool)
        wire: dict = {
            "name": tool.name,
            "description": tool.description,
            "input_schema": schema,
        }
        if strict:
            strict_schema = strictify_schema(schema)
            if strict_schema is not None:
                wire["input_schema"] = strict_schema
                wire["strict"] = True
        return wire
