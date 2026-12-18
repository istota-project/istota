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

import json
import logging
from collections.abc import AsyncIterator

import httpx

from .openai_compat import (
    NO_VISION_TOOL_IMAGE_NOTE,
    scrub_secret,
    strict_tools_enabled,
    strictify_schema,
)
from .provider import (
    StreamDone,
    StreamError,
    StreamEvent,
    TextDelta,
    ThinkingDelta,
    ToolCallDelta,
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
    Usage,
    decode_tool_arguments,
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

# Messages API stop_reason -> istota's. `refusal` arrives as HTTP 200 and maps
# to `content_filter` so it carries the truncation marker rather than reading
# as a clean answer (NB-15). Anything absent here (`pause_turn`, which only
# server tools produce, or a new value) is an error naming the raw value.
_STOP_REASON_MAP = {
    "end_turn": "end_turn",
    "stop_sequence": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "max_tokens",
    "refusal": "content_filter",
}

# An in-stream `error` event's type -> the HTTP status the same error carries
# as a response, so `classify_error` and `_classify_native_error` read an
# in-stream error the way they read a non-200 one.
_ERROR_TYPE_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "billing_error": 402,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
}

_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)

TRUNCATED_STREAM = "Stream ended without completion (no message_stop); response likely truncated."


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


def _merge_usage(running: dict[str, int], reported) -> None:
    """Lay a usage object's counts over ``running``, in place.

    The documented counts are cumulative, so a field ``message_delta`` reports
    replaces the one ``message_start`` gave. A null or non-integer count is
    skipped rather than trusted.
    """
    if not isinstance(reported, dict):
        return
    for name in _USAGE_FIELDS:
        value = reported.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            running[name] = value


def _usage_from_wire(running: dict[str, int]) -> Usage:
    """Anthropic's counts in ``Usage``'s OpenAI-compatible reading.

    Anthropic's ``input_tokens`` leaves out cache reads and writes, while
    ``Usage.input_tokens`` is the prompt with reads included: ``price_usage``
    subtracts the reads back out and prices writes on top (ISSUE-1165).
    """
    cache_read = running.get("cache_read_input_tokens", 0)
    return Usage(
        input_tokens=running.get("input_tokens", 0) + cache_read,
        output_tokens=running.get("output_tokens", 0),
        cache_read_tokens=cache_read,
        cache_write_tokens=running.get("cache_creation_input_tokens", 0),
        cost_usd=None,
    )


def _text_so_far(slots: dict[int, dict]) -> list[TextContent]:
    text = "".join(slots[i]["text"] for i in sorted(slots) if slots[i]["type"] == "text")
    return [TextContent(text=text)] if text else []


def _in_stream_error_detail(error) -> str:
    """``HTTP <status>: <type>: <message>`` for an SSE ``error`` event."""
    if not isinstance(error, dict):
        return str(error or "stream error")
    error_type = str(error.get("type") or "")
    message = str(error.get("message") or "")
    detail = f"{error_type}: {message}" if error_type else (message or "stream error")
    status = _ERROR_TYPE_STATUS.get(error_type)
    return f"HTTP {status}: {detail}" if status else detail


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

    async def stream(
        self,
        system_prompt: str,
        messages: list[Message],
        tools: list[ToolSchema],
        *,
        model: str = "",
        max_tokens: int = 16384,
        reasoning_effort: str | None = None,
        render_tool_images: bool = False,
        prompt_caching: bool | None = None,
        reasoning_replay: str | None = None,
        cache_affinity_key: str | None = None,
        strict_tool_schemas: str | None = None,
        thinking: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        try:
            body = self._build_request(
                system_prompt,
                messages,
                tools,
                model,
                max_tokens,
                reasoning_effort=reasoning_effort,
                render_tool_images=render_tool_images,
                prompt_caching=prompt_caching,
                reasoning_replay=reasoning_replay,
                cache_affinity_key=cache_affinity_key,
                strict_tool_schemas=strict_tool_schemas,
                thinking=thinking,
            )
        except PrefillRefused as e:
            # Named here rather than sent: every model from 4.6 on answers a
            # prefill with a 400, and this one says why.
            yield StreamError(
                message=AssistantMessage(
                    stop_reason="error", error_message=f"HTTP 400: {e}", model=model
                )
            )
            return
        try:
            async with self._client.stream("POST", "/messages", json=body) as resp:
                if resp.status_code != 200:
                    error_body = await resp.aread()
                    if isinstance(error_body, bytes):
                        text = error_body.decode("utf-8", errors="replace")
                    else:
                        text = str(error_body)
                    error_message = f"HTTP {resp.status_code}: {self.scrub(text)[:500]}"
                    # Written for `session.retry._RETRY_AFTER_RE`, so a 429 or
                    # 529 waits as long as Anthropic asks.
                    retry_after = (resp.headers.get("retry-after") or "").strip()
                    if retry_after:
                        error_message += f"; retry-after: {self.scrub(retry_after)[:64]}"
                    yield StreamError(
                        message=AssistantMessage(
                            stop_reason="error", error_message=error_message, model=model
                        )
                    )
                    return
                async for event in self._parse_sse(resp.aiter_lines(), model):
                    yield event
        except (httpx.ConnectError, httpx.TimeoutException, httpx.HTTPError, OSError) as e:
            yield StreamError(
                message=AssistantMessage(
                    stop_reason="error",
                    error_message=self.scrub(f"Connection error: {e}"),
                    model=model,
                )
            )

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

    async def _parse_sse(
        self, lines: AsyncIterator[str], model: str = ""
    ) -> AsyncIterator[StreamEvent]:
        """Messages API SSE events as stream events, ending in one done or error.

        Only ``data:`` lines are read; the event name is the payload's
        ``type``. Each content block is a slot keyed by its ``index``, so the
        assembled message keeps the blocks in wire order.
        """
        slots: dict[int, dict] = {}
        usage: dict[str, int] = {}
        stop_reason: str | None = None
        saw_message_stop = False
        unknown_types: set[str] = set()

        async for raw in lines:
            line = raw.strip()
            if not line.startswith("data:"):
                continue
            payload = line[len("data:") :].strip()
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                logger.debug("Skipping non-JSON SSE payload: %s", payload[:100])
                continue
            if not isinstance(data, dict):
                continue
            kind = data.get("type")

            if kind == "message_start":
                message = data.get("message")
                if isinstance(message, dict):
                    _merge_usage(usage, message.get("usage"))

            elif kind == "content_block_start":
                index = data.get("index")
                block = data.get("content_block")
                if not isinstance(index, int) or not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text":
                    slots[index] = {"type": "text", "text": str(block.get("text") or "")}
                elif block_type == "tool_use":
                    call_id = str(block.get("id") or "")
                    name = str(block.get("name") or "")
                    slots[index] = {"type": "tool_use", "id": call_id, "name": name, "json": ""}
                    yield ToolCallDelta(id=call_id, name=name, arguments_delta="")
                elif block_type == "thinking":
                    slots[index] = {
                        "type": "thinking",
                        "thinking": str(block.get("thinking") or ""),
                        "signature": str(block.get("signature") or ""),
                    }
                elif block_type == "redacted_thinking":
                    slots[index] = {"type": "redacted_thinking", "data": block.get("data", "")}

            elif kind == "content_block_delta":
                index = data.get("index")
                slot = slots.get(index) if isinstance(index, int) else None
                delta = data.get("delta")
                if slot is None or not isinstance(delta, dict):
                    continue
                delta_type = delta.get("type")
                if delta_type == "text_delta" and slot["type"] == "text":
                    text = str(delta.get("text") or "")
                    if text:
                        slot["text"] += text
                        yield TextDelta(text=text)
                elif delta_type == "input_json_delta" and slot["type"] == "tool_use":
                    partial = str(delta.get("partial_json") or "")
                    slot["json"] += partial
                    yield ToolCallDelta(id=slot["id"], name=slot["name"], arguments_delta=partial)
                elif delta_type == "thinking_delta" and slot["type"] == "thinking":
                    thinking = str(delta.get("thinking") or "")
                    if thinking:
                        slot["thinking"] += thinking
                        yield ThinkingDelta(thinking=thinking)
                elif delta_type == "signature_delta" and slot["type"] == "thinking":
                    slot["signature"] = str(delta.get("signature") or "")

            elif kind == "message_delta":
                delta = data.get("delta")
                if isinstance(delta, dict) and delta.get("stop_reason"):
                    stop_reason = str(delta["stop_reason"])
                _merge_usage(usage, data.get("usage"))

            elif kind == "message_stop":
                saw_message_stop = True
                break

            elif kind == "error":
                detail = _in_stream_error_detail(data.get("error"))
                yield StreamError(
                    message=AssistantMessage(
                        content=_text_so_far(slots),
                        stop_reason="error",
                        error_message=self.scrub(f"Provider error frame: {detail}"),
                        model=model,
                    )
                )
                return

            elif kind not in ("content_block_stop", "ping"):
                kind_name = str(kind)
                if kind_name not in unknown_types:
                    unknown_types.add(kind_name)
                    logger.debug("Skipping unknown Messages SSE event type %r", kind_name[:100])

        # No message_stop and no stop_reason: the connection or a gateway cut
        # the response off, and the partial text must not pass as an answer
        # (NB-2). The task's retry applies instead.
        if stop_reason is None and not saw_message_stop:
            yield StreamError(
                message=AssistantMessage(
                    content=_text_so_far(slots),
                    stop_reason="error",
                    error_message=TRUNCATED_STREAM,
                    model=model,
                )
            )
            return

        yield StreamDone(message=self._assemble_message(slots, stop_reason, usage, model))

    @staticmethod
    def _assemble_message(
        slots: dict[int, dict],
        stop_reason: str | None,
        usage: dict[str, int],
        model: str,
    ) -> AssistantMessage:
        """The final message, its blocks in wire order.

        Thinking is not moved to the front as the compat provider does: the
        API refuses a replay whose thinking blocks are reordered, edited or
        partly dropped, so each block's ``details`` holds exactly what came
        off the wire and keeps its position.
        """
        content: list = []
        for index in sorted(slots):
            slot = slots[index]
            if slot["type"] == "thinking":
                content.append(
                    ThinkingContent(
                        thinking=slot["thinking"],
                        details=[
                            {
                                "type": "thinking",
                                "thinking": slot["thinking"],
                                "signature": slot["signature"],
                            }
                        ],
                        source_field=ANTHROPIC_THINKING_SOURCE,
                    )
                )
            elif slot["type"] == "redacted_thinking":
                content.append(
                    ThinkingContent(
                        thinking="",
                        details=[{"type": "redacted_thinking", "data": slot["data"]}],
                        source_field=ANTHROPIC_THINKING_SOURCE,
                    )
                )
            elif slot["type"] == "text":
                if slot["text"]:
                    content.append(TextContent(text=slot["text"]))
            elif slot["type"] == "tool_use":
                arguments, arguments_error = decode_tool_arguments(slot["json"])
                content.append(
                    ToolCallContent(
                        id=slot["id"],
                        name=slot["name"],
                        arguments=arguments,
                        arguments_error=arguments_error,
                    )
                )

        mapped = _STOP_REASON_MAP.get(stop_reason or "")
        error_message = None
        if mapped is None:
            mapped = "error"
            error_message = (
                f"Provider returned stop_reason={stop_reason!r}, which the native brain "
                "does not handle"
            )
        return AssistantMessage(
            content=content,
            usage=_usage_from_wire(usage),
            stop_reason=mapped,
            error_message=error_message,
            model=model,
        )
