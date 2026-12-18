"""Anthropic Messages API provider: request and response.

Request bodies are built directly (`_build_request`) and read as plain data;
no socket is opened. The breakpoint cases mirror `test_prompt_caching.py`'s
`TestBreakpointPolicy` and `TestCacheTtl` for the Messages shapes. The
response side is fed literal SSE lines in the documented shapes, through
`_parse_sse` or through `stream()` over the fake client in `_fake_http`.
"""

import json

import httpx
import pytest

from istota.brain.claude_code import is_usage_limit_error
from istota.brain.native import _classify_native_error
from istota.llm import catalog
from istota.llm.anthropic_messages import (
    ANTHROPIC_THINKING_SOURCE,
    ANTHROPIC_VERSION,
    PREFILL_REFUSAL,
    AnthropicMessagesProvider,
    PrefillRefused,
)
from istota.llm.openai_compat import (
    NO_VISION_TOOL_IMAGE_NOTE,
    is_reasoning_rejection,
    scrub_secret,
)
from istota.llm.provider import (
    StreamDone,
    StreamError,
    TextDelta,
    ThinkingDelta,
    ToolCallDelta,
)
from istota.llm.types import (
    AssistantMessage,
    ImageContent,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolParameter,
    ToolResultMessage,
    ToolSchema,
    Usage,
    UserMessage,
)
from istota.session.retry import _extract_retry_after, classify_error
from istota.session.usage import price_usage

from ._fake_http import FakeClient, FakeStreamResponse
from .test_session_compaction import _no_tool_server  # noqa: F401 — the fixture, used by name below


def _provider(**kw):
    return AnthropicMessagesProvider(api_key="sk-ant-test-key", base_url="https://x/v1", **kw)


def _user(text):
    return UserMessage(content=[TextContent(text=text)])


def _tool(name="Read"):
    return ToolSchema(
        name=name,
        description="read a file",
        parameters=[
            ToolParameter(name="file_path", type="string"),
            ToolParameter(name="limit", type="integer", required=False),
        ],
    )


def _body(provider=None, system="sys", messages=None, tools=None, **kw):
    provider = provider or _provider()
    messages = [_user("hi")] if messages is None else messages
    return provider._build_request(system, messages, tools or [], "claude-x", 1000, **kw)


def _signed(text="", signature="sig-abc"):
    return ThinkingContent(
        thinking=text,
        details=[{"type": "thinking", "thinking": text, "signature": signature}],
        source_field=ANTHROPIC_THINKING_SOURCE,
    )


# --------------------------------------------------------------------------- #
# Headers and provider properties
# --------------------------------------------------------------------------- #


class TestHeaders:
    def test_the_key_goes_in_x_api_key_with_the_pinned_version(self):
        headers = _provider()._client.headers
        assert headers["x-api-key"] == "sk-ant-test-key"
        assert headers["anthropic-version"] == ANTHROPIC_VERSION == "2026-10-21"
        assert headers["content-type"] == "application/json"
        assert "authorization" not in headers

    def test_no_attribution_headers(self):
        headers = _provider()._client.headers
        assert "http-referer" not in headers
        assert "x-title" not in headers

    def test_an_operator_header_wins_whatever_its_case(self):
        p = _provider(extra_headers={"Anthropic-Version": "2099-01-01", "anthropic-beta": "b1"})
        headers = p._client.headers
        assert headers.get_list("anthropic-version") == ["2099-01-01"]
        assert headers["anthropic-beta"] == "b1"

    def test_the_client_hangs_off_the_versioned_root(self):
        assert str(_provider()._client.base_url) == "https://x/v1/"


class TestProperties:
    def test_wire_api_and_prefix_binding(self):
        p = _provider()
        assert p.wire_api == "messages"
        assert p.reasoning_bound_to_prefix is True
        assert p.prompt_cache_key is False

    def test_settings_are_read_back(self):
        p = _provider(
            prompt_caching=True,
            prompt_cache_ttl="1h",
            reasoning_replay="off",
            strict_tool_schemas="auto",
        )
        assert p.prompt_caching is True
        assert p.prompt_cache_ttl == "1h"
        assert p.reasoning_replay == "off"
        assert p.strict_tool_schemas == "auto"

    def test_defaults(self):
        p = _provider()
        assert p.prompt_caching is False
        assert p.prompt_cache_ttl == "5m"
        assert p.reasoning_replay == "auto"
        assert p.strict_tool_schemas == "off"

    @pytest.mark.parametrize(
        "field,value,fallback",
        [
            ("reasoning_replay", "sometimes", "auto"),
            ("prompt_cache_ttl", "2h", "5m"),
            ("strict_tool_schemas", "maybe", "off"),
        ],
    )
    def test_an_unknown_value_warns_and_falls_back(self, caplog, field, value, fallback):
        caplog.set_level("WARNING", logger="istota.llm.anthropic_messages")
        p = _provider(**{field: value})
        assert getattr(p, field) == fallback
        assert any(field in r.message for r in caplog.records)

    async def test_aclose_closes_the_client(self):
        p = _provider()
        await p.aclose()
        assert p._client.is_closed


class TestScrub:
    def test_scrub_removes_the_key(self):
        p = _provider()
        assert p.scrub("bad key sk-ant-test-key here") == "bad key [redacted] here"

    def test_scrub_secret_is_the_one_rule(self):
        assert scrub_secret("x sk-ant-test-key y", "sk-ant-test-key") == "x [redacted] y"
        # A placeholder key under eight characters is left alone.
        assert scrub_secret("k in a sentence", "k") == "k in a sentence"
        assert scrub_secret("anything", "") == "anything"


# --------------------------------------------------------------------------- #
# The request body
# --------------------------------------------------------------------------- #


class TestRequestBody:
    def test_the_minimal_body(self):
        body = _body()
        assert body == {
            "model": "claude-x",
            "max_tokens": 1000,
            "stream": True,
            "system": [{"type": "text", "text": "sys"}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        }

    def test_no_sampling_or_choice_fields_ever(self):
        body = _body(
            tools=[_tool()],
            reasoning_effort="high",
            thinking="adaptive",
            cache_affinity_key="attempt-key",
        )
        for field in (
            "temperature",
            "top_p",
            "top_k",
            "tool_choice",
            "stop_sequences",
            "metadata",
            "prompt_cache_key",
            "reasoning_effort",
            "stream_options",
        ):
            assert field not in body

    def test_system_omitted_when_empty(self):
        assert "system" not in _body(system="")

    def test_tools_omitted_when_none(self):
        assert "tools" not in _body()

    def test_tools_carry_input_schema(self):
        body = _body(tools=[_tool()])
        assert body["tools"] == [
            {
                "name": "Read",
                "description": "read a file",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["file_path"],
                },
            }
        ]

    def test_strict_on_sends_the_strict_schema(self):
        body = _body(_provider(strict_tool_schemas="on"), tools=[_tool()])
        tool = body["tools"][0]
        assert tool["strict"] is True
        assert tool["input_schema"] == {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "limit": {"type": ["integer", "null"]},
            },
            "required": ["file_path", "limit"],
            "additionalProperties": False,
        }

    def test_the_per_call_override_turns_strict_off(self):
        body = _body(_provider(strict_tool_schemas="on"), tools=[_tool()], strict_tool_schemas="off")
        assert "strict" not in body["tools"][0]

    def test_strict_auto_follows_the_catalogue_by_the_request_model(self):
        try:
            catalog.set_model_overrides({"claude-x": {"supports_structured_outputs": True}})
            assert _body(_provider(strict_tool_schemas="auto"), tools=[_tool()])["tools"][0]["strict"]
            catalog.set_model_overrides({})
            assert "strict" not in _body(_provider(strict_tool_schemas="auto"), tools=[_tool()])["tools"][0]
        finally:
            catalog.set_model_overrides({})

    def test_thinking_only_when_asked(self):
        assert "thinking" not in _body()
        assert _body(thinking="adaptive")["thinking"] == {"type": "adaptive"}

    def test_thinking_not_sent_with_replay_off(self):
        assert "thinking" not in _body(_provider(reasoning_replay="off"), thinking="adaptive")
        assert "thinking" not in _body(thinking="adaptive", reasoning_replay="off")

    def test_effort_goes_in_output_config(self):
        assert _body(reasoning_effort="xhigh")["output_config"] == {"effort": "xhigh"}

    def test_no_output_config_without_an_effort(self):
        assert "output_config" not in _body()
        assert "output_config" not in _body(reasoning_effort="  ")

    def test_no_output_config_when_the_provider_switch_is_off(self):
        body = _body(_provider(reasoning_effort=False), reasoning_effort="high", thinking="adaptive")
        assert "output_config" not in body
        assert body["thinking"] == {"type": "adaptive"}


# --------------------------------------------------------------------------- #
# Messages on the wire
# --------------------------------------------------------------------------- #


def _wire(messages, replay="auto", render_tool_images=False):
    return AnthropicMessagesProvider._messages_to_wire(messages, replay, render_tool_images)


class TestUserMessages:
    def test_text_and_images(self):
        msg = UserMessage(
            content=[
                TextContent(text="look"),
                ImageContent(media_type="image/png", data="aGk=", display_name="shot.png"),
            ]
        )
        assert _wire([msg]) == [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look"},
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": "aGk="},
                    },
                ],
            }
        ]
        assert "shot.png" not in json.dumps(_wire([msg]))

    def test_empty_text_is_skipped(self):
        msg = UserMessage(content=[TextContent(text=""), TextContent(text="x")])
        assert _wire([msg])[0]["content"] == [{"type": "text", "text": "x"}]


class TestAssistantMessages:
    def test_blocks_keep_their_order(self):
        msgs = [
            _user("go"),
            AssistantMessage(
                content=[
                    _signed("", "sig-1"),
                    TextContent(text="first"),
                    ToolCallContent(id="tu_1", name="Read", arguments={"file_path": "/a"}),
                    _signed("", "sig-2"),
                    TextContent(text="second"),
                ]
            ),
            _user("next"),
        ]
        assistant = _wire(msgs)[1]
        assert assistant == {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "sig-1"},
                {"type": "text", "text": "first"},
                {"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": "/a"}},
                {"type": "thinking", "thinking": "", "signature": "sig-2"},
                {"type": "text", "text": "second"},
            ],
        }

    def test_a_thinking_block_goes_back_byte_for_byte(self):
        item = {"type": "thinking", "thinking": "step one\nstep two", "signature": "EqQBCkYIBxgC=="}
        redacted = {"type": "redacted_thinking", "data": "EmwKAhgBEgy3va=="}
        thinking = ThinkingContent(
            thinking="step one\nstep two",
            details=[item, redacted],
            source_field=ANTHROPIC_THINKING_SOURCE,
        )
        msgs = [_user("go"), AssistantMessage(content=[thinking, TextContent(text="ok")]), _user("more")]
        sent = _wire(msgs)[1]["content"]
        assert json.dumps(sent[:2], sort_keys=True) == json.dumps([item, redacted], sort_keys=True)

    def test_the_wire_never_aliases_the_stored_thinking(self):
        item = {"type": "thinking", "thinking": "", "signature": "s"}
        thinking = ThinkingContent(details=[item], source_field=ANTHROPIC_THINKING_SOURCE)
        msgs = [_user("go"), AssistantMessage(content=[thinking]), _user("more")]
        _wire(msgs)[1]["content"][0]["cache_control"] = {"type": "ephemeral"}
        assert item == {"type": "thinking", "thinking": "", "signature": "s"}

    def test_replay_on_sends_the_same_as_auto(self):
        msgs = [_user("go"), AssistantMessage(content=[_signed(), TextContent(text="a")]), _user("b")]
        assert _wire(msgs, "on") == _wire(msgs, "auto")

    def test_replay_off_sends_no_thinking(self):
        msgs = [_user("go"), AssistantMessage(content=[_signed(), TextContent(text="a")]), _user("b")]
        assert _wire(msgs, "off")[1]["content"] == [{"type": "text", "text": "a"}]

    def test_another_providers_reasoning_is_never_sent(self):
        foreign = ThinkingContent(
            thinking="r",
            details=[{"type": "reasoning.text", "text": "r"}],
            source_field="reasoning_details",
        )
        msgs = [_user("go"), AssistantMessage(content=[foreign, TextContent(text="a")]), _user("b")]
        assert _wire(msgs)[1]["content"] == [{"type": "text", "text": "a"}]

    def test_empty_text_is_skipped(self):
        msgs = [
            _user("go"),
            AssistantMessage(content=[TextContent(text=""), ToolCallContent(id="t", name="Read")]),
            ToolResultMessage(tool_call_id="t", content=[TextContent(text="r")]),
        ]
        assert _wire(msgs)[1]["content"] == [
            {"type": "tool_use", "id": "t", "name": "Read", "input": {}}
        ]

    def test_an_assistant_message_left_empty_is_dropped(self):
        msgs = [_user("go"), AssistantMessage(content=[TextContent(text="")]), _user("again")]
        wire = _wire(msgs)
        assert [m["role"] for m in wire] == ["user"]
        assert wire[0]["content"] == [
            {"type": "text", "text": "go"},
            {"type": "text", "text": "again"},
        ]

    def test_bad_argument_json_replays_as_an_empty_input(self):
        call = ToolCallContent(id="t", name="Read", arguments={}, arguments_error="arguments are not valid JSON")
        msgs = [
            _user("go"),
            AssistantMessage(content=[call]),
            ToolResultMessage(tool_call_id="t", content=[TextContent(text="bad")], is_error=True),
        ]
        assert _wire(msgs)[1]["content"][0]["input"] == {}


class TestToolResults:
    def _exchange(self, *results, after=()):
        calls = [ToolCallContent(id=r.tool_call_id, name="Read") for r in results]
        return [_user("go"), AssistantMessage(content=calls), *results, *after]

    def test_a_result_becomes_a_tool_result_block(self):
        wire = _wire(self._exchange(ToolResultMessage(tool_call_id="t1", content=[TextContent(text="out")])))
        assert wire[2] == {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "out"}]}
            ],
        }

    def test_is_error_is_sent_only_when_set(self):
        orphan = ToolResultMessage(
            tool_call_id="t1",
            content=[TextContent(text="[interrupted: no result recorded]")],
            is_error=True,
        )
        block = _wire(self._exchange(orphan))[2]["content"][0]
        assert block["is_error"] is True

    def test_an_empty_result_carries_no_content(self):
        block = _wire(self._exchange(ToolResultMessage(tool_call_id="t1")))[2]["content"][0]
        assert block == {"type": "tool_result", "tool_use_id": "t1"}

    def test_images_ride_inside_the_result_with_vision(self):
        result = ToolResultMessage(
            tool_call_id="t1",
            content=[TextContent(text="see"), ImageContent(media_type="image/jpeg", data="Zm9v")],
        )
        block = _wire(self._exchange(result), render_tool_images=True)[2]["content"][0]
        assert block["content"] == [
            {"type": "text", "text": "see"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "Zm9v"}},
        ]

    def test_images_become_the_note_without_vision(self):
        result = ToolResultMessage(
            tool_call_id="t1",
            content=[
                TextContent(text="see"),
                ImageContent(media_type="image/jpeg", data="Zm9v"),
                ImageContent(media_type="image/png", data="YmFy"),
            ],
        )
        block = _wire(self._exchange(result), render_tool_images=False)[2]["content"][0]
        assert block["content"] == [
            {"type": "text", "text": "see"},
            {"type": "text", "text": NO_VISION_TOOL_IMAGE_NOTE},
        ]
        assert NO_VISION_TOOL_IMAGE_NOTE == "[image output omitted: model has no vision support]"

    def test_results_and_a_steer_share_one_user_turn_results_first(self):
        msgs = self._exchange(
            ToolResultMessage(tool_call_id="t1", content=[TextContent(text="one")]),
            ToolResultMessage(tool_call_id="t2", content=[TextContent(text="two")]),
            after=[_user("steer: look at b instead")],
        )
        wire = _wire(msgs)
        assert [m["role"] for m in wire] == ["user", "assistant", "user"]
        content = wire[2]["content"]
        assert [b["type"] for b in content] == ["tool_result", "tool_result", "text"]
        assert [b.get("tool_use_id") for b in content[:2]] == ["t1", "t2"]
        assert content[2]["text"] == "steer: look at b instead"

    def test_a_user_message_before_the_results_still_goes_after_them(self):
        msgs = [
            _user("go"),
            AssistantMessage(content=[ToolCallContent(id="t1", name="Read")]),
            _user("nudge"),
            ToolResultMessage(tool_call_id="t1", content=[TextContent(text="one")]),
        ]
        content = _wire(msgs)[2]["content"]
        assert [b["type"] for b in content] == ["tool_result", "text"]


class TestPrefill:
    def test_a_trailing_assistant_turn_is_refused(self):
        msgs = [_user("go"), AssistantMessage(content=[TextContent(text="Sure, ")])]
        with pytest.raises(PrefillRefused) as exc:
            _wire(msgs)
        assert str(exc.value) == PREFILL_REFUSAL
        assert PREFILL_REFUSAL == "request ends on an assistant turn (prefill is not supported)"

    def test_build_request_refuses_it_too(self):
        msgs = [_user("go"), AssistantMessage(content=[TextContent(text="Sure, ")])]
        with pytest.raises(PrefillRefused):
            _body(messages=msgs)

    def test_a_trailing_empty_assistant_is_dropped_not_refused(self):
        msgs = [_user("go"), AssistantMessage(content=[TextContent(text="")])]
        assert [m["role"] for m in _wire(msgs)] == ["user"]


# --------------------------------------------------------------------------- #
# Cache breakpoints
# --------------------------------------------------------------------------- #

_CC = {"type": "ephemeral"}
_CC_1H = {"type": "ephemeral", "ttl": "1h"}


def _markers(body) -> list[tuple[str, dict]]:
    """Every block carrying ``cache_control``, labelled by where it sits."""
    found = []
    for tool in body.get("tools", []):
        if "cache_control" in tool:
            found.append(("tool:" + tool["name"], tool["cache_control"]))
    for block in body.get("system", []):
        if "cache_control" in block:
            found.append(("system", block["cache_control"]))
    for i, msg in enumerate(body["messages"]):
        for block in msg["content"]:
            if "cache_control" in block:
                found.append((f"{i}:{msg['role']}:{block['type']}", block["cache_control"]))
    return found


def _turns():
    return [_user("first"), AssistantMessage(content=[TextContent(text="a")]), _user("last")]


class TestCachingOff:
    def test_no_cache_control_by_default(self):
        body = _body(tools=[_tool()], messages=_turns())
        assert "cache_control" not in json.dumps(body)


class TestBreakpointPolicy:
    def test_the_four_positions(self):
        body = _body(_provider(prompt_caching=True), tools=[_tool("A"), _tool("B")], messages=_turns())
        assert _markers(body) == [
            ("tool:B", _CC),
            ("system", _CC),
            ("0:user:text", _CC),
            ("2:user:text", _CC),
        ]

    def test_a_single_turn_request_has_one_message_marker(self):
        body = _body(_provider(prompt_caching=True), tools=[_tool()])
        assert _markers(body) == [("tool:Read", _CC), ("system", _CC), ("0:user:text", _CC)]

    def test_the_marker_goes_on_the_last_block_of_the_message(self):
        msg = UserMessage(
            content=[TextContent(text="look"), ImageContent(media_type="image/png", data="aGk=")]
        )
        body = _body(_provider(prompt_caching=True), system="", messages=[msg])
        assert _markers(body) == [("0:user:image", _CC)]

    def test_rolling_moves_to_the_latest_message(self):
        p = _provider(prompt_caching=True)
        turn1 = _body(p, messages=[_user("first")])
        turn2 = _body(p, messages=_turns())
        assert [label for label, _ in _markers(turn1)] == ["system", "0:user:text"]
        assert [label for label, _ in _markers(turn2)] == ["system", "0:user:text", "2:user:text"]
        assert turn2["messages"][-1]["content"][-1]["text"] == "last"

    def test_a_tool_result_takes_the_rolling_marker(self):
        msgs = [
            _user("go"),
            AssistantMessage(content=[ToolCallContent(id="t1", name="Read")]),
            ToolResultMessage(tool_call_id="t1", content=[TextContent(text="out")]),
        ]
        body = _body(_provider(prompt_caching=True), system="", messages=msgs)
        assert [label for label, _ in _markers(body)] == ["0:user:text", "2:user:tool_result"]

    def test_never_more_than_four(self):
        msgs = []
        for i in range(8):
            msgs.append(_user(f"u{i}"))
            msgs.append(AssistantMessage(content=[_signed(), TextContent(text=f"a{i}")]))
        msgs.append(_user("end"))
        tools = [_tool(f"T{i}") for i in range(5)]
        body = _body(_provider(prompt_caching=True), tools=tools, messages=msgs)
        assert len(_markers(body)) == 4

    def test_thinking_and_empty_text_are_never_marked(self):
        body = {
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "answer"},
                        {"type": "text", "text": ""},
                        {"type": "thinking", "thinking": "", "signature": "s"},
                        {"type": "redacted_thinking", "data": "d"},
                    ],
                }
            ]
        }
        AnthropicMessagesProvider._apply_cache_breakpoints(body, "5m")
        content = body["messages"][0]["content"]
        assert content[0]["cache_control"] == _CC
        assert all("cache_control" not in b for b in content[1:])

    def test_a_message_with_nothing_cacheable_gets_no_marker(self):
        body = {
            "messages": [
                {"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": "s"}]}
            ]
        }
        AnthropicMessagesProvider._apply_cache_breakpoints(body, "5m")
        assert "cache_control" not in json.dumps(body)

    def test_the_stored_messages_are_not_marked(self):
        msgs = _turns()
        _body(_provider(prompt_caching=True), messages=msgs)
        assert msgs[0].content == [TextContent(text="first")]


class TestPerRequestOverride:
    def test_false_on_the_request_beats_a_caching_provider(self):
        body = _body(_provider(prompt_caching=True), tools=[_tool()], prompt_caching=False)
        assert "cache_control" not in json.dumps(body)

    def test_none_on_the_request_keeps_the_provider_setting(self):
        body = _body(_provider(prompt_caching=True), prompt_caching=None)
        assert _markers(body)

    def test_true_on_the_request_turns_it_on(self):
        assert _markers(_body(prompt_caching=True))


class TestCacheTtl:
    def _body(self, provider, **kw):
        return _body(provider, tools=[_tool()], messages=_turns(), **kw)

    def test_1h_on_every_breakpoint(self):
        markers = _markers(self._body(_provider(prompt_caching=True, prompt_cache_ttl="1h")))
        assert len(markers) == 4
        assert all(cc == _CC_1H for _, cc in markers)

    def test_5m_writes_the_bare_ephemeral_marker(self):
        markers = _markers(self._body(_provider(prompt_caching=True, prompt_cache_ttl="5m")))
        assert len(markers) == 4
        assert all(cc == _CC for _, cc in markers)

    def test_an_unknown_ttl_runs_as_5m(self):
        markers = _markers(self._body(_provider(prompt_caching=True, prompt_cache_ttl="2h")))
        assert markers and all(cc == _CC for _, cc in markers)

    def test_a_summary_request_carries_no_breakpoint_at_1h(self):
        body = self._body(_provider(prompt_caching=True, prompt_cache_ttl="1h"), prompt_caching=False)
        assert "cache_control" not in json.dumps(body)
        assert '"ttl"' not in json.dumps(body)


# --------------------------------------------------------------------------- #
# The response: SSE parsing and the assembled message
# --------------------------------------------------------------------------- #

_TEXT_ONLY = """\
event: message_start
data: {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "content": [], "model": "claude-x", "stop_reason": null, "stop_sequence": null, "usage": {"input_tokens": 25, "output_tokens": 1}}}

event: content_block_start
data: {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}

event: ping
data: {"type": "ping"}

event: content_block_delta
data: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello"}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " world"}}

event: content_block_stop
data: {"type": "content_block_stop", "index": 0}

event: message_delta
data: {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": null}, "usage": {"output_tokens": 15}}

event: message_stop
data: {"type": "message_stop"}
"""

# Thinking with an omitted display (an empty thinking_delta and a signature),
# then text, then two tool calls whose input JSON arrives in pieces.
_THINKING_TEXT_TOOLS = """\
event: message_start
data: {"type": "message_start", "message": {"id": "msg_2", "type": "message", "role": "assistant", "content": [], "model": "claude-x", "stop_reason": null, "usage": {"input_tokens": 100, "output_tokens": 1}}}

event: content_block_start
data: {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": ""}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "EqQBsig=="}}

event: content_block_stop
data: {"type": "content_block_stop", "index": 0}

event: content_block_start
data: {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Reading both."}}

event: content_block_stop
data: {"type": "content_block_stop", "index": 1}

event: content_block_start
data: {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_a", "name": "Read", "input": {}}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "{\\"file_path\\": "}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "\\"a.txt\\"}"}}

event: content_block_stop
data: {"type": "content_block_stop", "index": 2}

event: content_block_start
data: {"type": "content_block_start", "index": 3, "content_block": {"type": "tool_use", "id": "toolu_b", "name": "Read", "input": {}}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 3, "delta": {"type": "input_json_delta", "partial_json": "{\\"file_path\\": \\"b"}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 3, "delta": {"type": "input_json_delta", "partial_json": ".txt\\", \\"limit\\": 5}"}}

event: content_block_stop
data: {"type": "content_block_stop", "index": 3}

event: message_delta
data: {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": null}, "usage": {"output_tokens": 89}}

event: message_stop
data: {"type": "message_stop"}
"""


def _lines(sse: str) -> list[str]:
    return sse.splitlines()


async def _aiter(lines):
    for line in lines:
        yield line


async def _parse(lines, provider=None):
    provider = provider or _provider()
    return [e async for e in provider._parse_sse(_aiter(lines), "claude-x")]


def _frame(payload: dict) -> list[str]:
    return [f"event: {payload['type']}", f"data: {json.dumps(payload)}", ""]


def _message(*frames, stop_reason="end_turn", usage=None, message_stop=True) -> list[str]:
    """A whole stream around ``frames``: message_start, the frames, the close."""
    lines = _frame({
        "type": "message_start",
        "message": {"id": "msg_x", "role": "assistant", "content": [], "usage": usage or {}},
    })
    for frame in frames:
        lines += _frame(frame)
    if stop_reason is not None:
        lines += _frame({"type": "message_delta", "delta": {"stop_reason": stop_reason}, "usage": {}})
    if message_stop:
        lines += _frame({"type": "message_stop"})
    return lines


def _text_block(index, text):
    return [
        {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": index},
    ]


def _thinking_block(index, text, signature):
    return [
        {"type": "content_block_start", "index": index,
         "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
        {"type": "content_block_delta", "index": index, "delta": {"type": "thinking_delta", "thinking": text}},
        {"type": "content_block_delta", "index": index, "delta": {"type": "signature_delta", "signature": signature}},
        {"type": "content_block_stop", "index": index},
    ]


def _tool_block(index, call_id, name, partial_json):
    return [
        {"type": "content_block_start", "index": index,
         "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}}},
        {"type": "content_block_delta", "index": index,
         "delta": {"type": "input_json_delta", "partial_json": partial_json}},
        {"type": "content_block_stop", "index": index},
    ]


class TestTextStream:
    async def test_text_deltas_then_one_done(self):
        events = await _parse(_lines(_TEXT_ONLY))
        assert events[:-1] == [TextDelta(text="Hello"), TextDelta(text=" world")]
        assert isinstance(events[-1], StreamDone)

    async def test_the_assembled_message(self):
        message = (await _parse(_lines(_TEXT_ONLY)))[-1].message
        assert message.content == [TextContent(text="Hello world")]
        assert message.text == "Hello world"
        assert message.stop_reason == "end_turn"
        assert message.model == "claude-x"
        assert message.error_message is None

    async def test_ping_and_an_unknown_event_are_skipped(self, caplog):
        caplog.set_level("DEBUG", logger="istota.llm.anthropic_messages")
        frames = [{"type": "ping"}, {"type": "future_event", "x": 1}, {"type": "future_event"}]
        events = await _parse(_message(*frames, *_text_block(0, "ok")))
        assert [type(e) for e in events] == [TextDelta, StreamDone]
        assert events[-1].message.text == "ok"
        unknown = [r for r in caplog.records if "future_event" in r.getMessage()]
        assert len(unknown) == 1, "an unknown event type is logged once"

    async def test_blank_event_and_non_json_lines_are_ignored(self):
        lines = ["", ": a comment", "event: message_start", "data: not json"]
        lines += _message(*_text_block(0, "ok"))
        assert (await _parse(lines))[-1].message.text == "ok"

    async def test_a_delta_with_an_unhashable_index_is_skipped(self):
        frames = _text_block(0, "ok") + [
            {"type": "content_block_delta", "index": [0], "delta": {"type": "text_delta", "text": "x"}},
        ]
        assert (await _parse(_message(*frames)))[-1].message.text == "ok"

    async def test_an_empty_text_block_is_dropped(self):
        frames = _text_block(0, "") + _tool_block(1, "toolu_1", "Read", "{}")
        message = (await _parse(_message(*frames, stop_reason="tool_use")))[-1].message
        assert [type(c) for c in message.content] == [ToolCallContent]


class TestThinkingAndTools:
    async def test_the_event_sequence(self):
        events = await _parse(_lines(_THINKING_TEXT_TOOLS))
        assert events[:-1] == [
            # The empty thinking_delta yields nothing: there is no text to show.
            TextDelta(text="Reading both."),
            ToolCallDelta(id="toolu_a", name="Read", arguments_delta=""),
            ToolCallDelta(id="toolu_a", name="Read", arguments_delta='{"file_path": '),
            ToolCallDelta(id="toolu_a", name="Read", arguments_delta='"a.txt"}'),
            ToolCallDelta(id="toolu_b", name="Read", arguments_delta=""),
            ToolCallDelta(id="toolu_b", name="Read", arguments_delta='{"file_path": "b'),
            ToolCallDelta(id="toolu_b", name="Read", arguments_delta='.txt", "limit": 5}'),
        ]
        assert isinstance(events[-1], StreamDone)

    async def test_the_assembled_blocks_in_wire_order(self):
        message = (await _parse(_lines(_THINKING_TEXT_TOOLS)))[-1].message
        assert message.content == [
            ThinkingContent(
                thinking="",
                details=[{"type": "thinking", "thinking": "", "signature": "EqQBsig=="}],
                source_field=ANTHROPIC_THINKING_SOURCE,
            ),
            TextContent(text="Reading both."),
            ToolCallContent(id="toolu_a", name="Read", arguments={"file_path": "a.txt"}),
            ToolCallContent(id="toolu_b", name="Read", arguments={"file_path": "b.txt", "limit": 5}),
        ]
        assert message.stop_reason == "tool_use"
        assert message.text == "Reading both."

    async def test_thinking_text_yields_thinking_deltas_and_lands_in_details(self):
        events = await _parse(_message(*_thinking_block(0, "Let me check.", "sig-1"), *_text_block(1, "Done.")))
        assert ThinkingDelta(thinking="Let me check.") in events
        message = events[-1].message
        assert message.content[0] == ThinkingContent(
            thinking="Let me check.",
            details=[{"type": "thinking", "thinking": "Let me check.", "signature": "sig-1"}],
            source_field=ANTHROPIC_THINKING_SOURCE,
        )
        assert message.text == "Done."

    async def test_interleaved_thinking_keeps_its_place(self):
        # The API refuses a replay whose thinking blocks are moved, so a block
        # between text and a tool call stays there rather than going first.
        frames = (
            _thinking_block(0, "", "sig-1")
            + _text_block(1, "First.")
            + _thinking_block(2, "", "sig-2")
            + _tool_block(3, "toolu_1", "Read", '{"file_path": "x"}')
        )
        message = (await _parse(_message(*frames, stop_reason="tool_use")))[-1].message
        assert [type(c) for c in message.content] == [
            ThinkingContent, TextContent, ThinkingContent, ToolCallContent,
        ]
        assert [c.details[0]["signature"] for c in message.content if isinstance(c, ThinkingContent)] == [
            "sig-1", "sig-2",
        ]

    async def test_a_redacted_block_is_kept_whole(self):
        frames = [
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "redacted_thinking", "data": "EmwKAhgBEgy3va3pzix"}},
            {"type": "content_block_stop", "index": 0},
            *_text_block(1, "Answer."),
        ]
        events = await _parse(_message(*frames))
        assert not any(isinstance(e, ThinkingDelta) for e in events)
        message = events[-1].message
        assert message.content[0] == ThinkingContent(
            thinking="",
            details=[{"type": "redacted_thinking", "data": "EmwKAhgBEgy3va3pzix"}],
            source_field=ANTHROPIC_THINKING_SOURCE,
        )
        assert message.text == "Answer."

    async def test_bad_tool_json_sets_arguments_error(self):
        frames = _tool_block(0, "toolu_1", "Read", '{"file_path": "x"')
        call = (await _parse(_message(*frames, stop_reason="tool_use")))[-1].message.tool_calls[0]
        assert call.arguments == {}
        assert call.arguments_error == "arguments are not valid JSON"

    async def test_a_tool_with_no_input_deltas_has_empty_arguments(self):
        frames = [
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Now", "input": {}}},
            {"type": "content_block_stop", "index": 0},
        ]
        call = (await _parse(_message(*frames, stop_reason="tool_use")))[-1].message.tool_calls[0]
        assert (call.id, call.name, call.arguments, call.arguments_error) == ("toolu_1", "Now", {}, None)

    async def test_the_assembled_message_replays_byte_for_byte(self):
        # Response to request: the next turn's body carries the blocks exactly
        # as they came off the wire, in the same order.
        message = (await _parse(_lines(_THINKING_TEXT_TOOLS)))[-1].message
        results = [
            ToolResultMessage(tool_call_id="toolu_a", content=[TextContent(text="A")]),
            ToolResultMessage(tool_call_id="toolu_b", content=[TextContent(text="B")]),
        ]
        body = _body(messages=[_user("go"), message, *results])
        assert body["messages"][1] == {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "EqQBsig=="},
                {"type": "text", "text": "Reading both."},
                {"type": "tool_use", "id": "toolu_a", "name": "Read", "input": {"file_path": "a.txt"}},
                {"type": "tool_use", "id": "toolu_b", "name": "Read",
                 "input": {"file_path": "b.txt", "limit": 5}},
            ],
        }


class TestStopReasons:
    @pytest.mark.parametrize(
        "wire,istota",
        [
            ("end_turn", "end_turn"),
            ("stop_sequence", "end_turn"),
            ("tool_use", "tool_use"),
            ("max_tokens", "max_tokens"),
            ("model_context_window_exceeded", "max_tokens"),
            ("refusal", "content_filter"),
        ],
    )
    async def test_the_table(self, wire, istota):
        message = (await _parse(_message(*_text_block(0, "x"), stop_reason=wire)))[-1].message
        assert message.stop_reason == istota
        assert message.error_message is None

    @pytest.mark.parametrize("wire", ["pause_turn", "something_new"])
    async def test_anything_else_is_an_error_naming_it(self, wire):
        message = (await _parse(_message(*_text_block(0, "x"), stop_reason=wire)))[-1].message
        assert message.stop_reason == "error"
        assert wire in message.error_message


class TestTruncation:
    async def test_no_message_stop_and_no_stop_reason_is_an_error(self):
        events = await _parse(_message(*_text_block(0, "partial"), stop_reason=None, message_stop=False))
        assert isinstance(events[-1], StreamError)
        message = events[-1].message
        assert message.stop_reason == "error"
        assert message.error_message == (
            "Stream ended without completion (no message_stop); response likely truncated."
        )
        assert message.text == "partial"

    async def test_a_stop_reason_without_message_stop_completes(self):
        events = await _parse(_message(*_text_block(0, "whole"), message_stop=False))
        assert isinstance(events[-1], StreamDone)
        assert events[-1].message.stop_reason == "end_turn"

    async def test_an_empty_stream_is_truncated(self):
        events = await _parse([])
        assert [type(e) for e in events] == [StreamError]


class TestInStreamErrors:
    def _error(self, error_type, message):
        return {"type": "error", "error": {"type": error_type, "message": message}}

    async def test_before_content(self):
        events = await _parse(_message(self._error("overloaded_error", "Overloaded"), stop_reason=None))
        assert [type(e) for e in events] == [StreamError]
        message = events[0].message
        assert message.stop_reason == "error"
        assert message.error_message == "Provider error frame: HTTP 529: overloaded_error: Overloaded"
        assert message.content == []
        verdict = classify_error(message.error_message)
        assert verdict.retryable and verdict.status_code == 529
        assert _classify_native_error(message.error_message) == "transient_api_error"

    async def test_after_content_keeps_the_text_so_far(self):
        frames = [
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Half an "}},
            self._error("api_error", "Internal server error"),
        ]
        events = await _parse(_message(*frames, stop_reason=None))
        assert events[0] == TextDelta(text="Half an ")
        message = events[-1].message
        assert isinstance(events[-1], StreamError)
        assert message.content == [TextContent(text="Half an ")]
        assert message.error_message == "Provider error frame: HTTP 500: api_error: Internal server error"

    @pytest.mark.parametrize(
        "error_type,status",
        [
            ("overloaded_error", 529),
            ("rate_limit_error", 429),
            ("api_error", 500),
            ("timeout_error", 504),
            ("invalid_request_error", 400),
            ("authentication_error", 401),
            ("permission_error", 403),
            ("not_found_error", 404),
            ("request_too_large", 413),
            ("billing_error", 402),
        ],
    )
    async def test_the_status_table(self, error_type, status):
        events = await _parse(_message(self._error(error_type, "m"), stop_reason=None))
        assert events[-1].message.error_message == f"Provider error frame: HTTP {status}: {error_type}: m"

    async def test_an_unknown_type_carries_no_status(self):
        events = await _parse(_message(self._error("brand_new_error", "m"), stop_reason=None))
        assert events[-1].message.error_message == "Provider error frame: brand_new_error: m"

    async def test_the_key_is_scrubbed(self):
        events = await _parse(_message(self._error("api_error", "echo sk-ant-test-key"), stop_reason=None))
        assert "sk-ant-test-key" not in events[-1].message.error_message
        assert "[redacted]" in events[-1].message.error_message


# --------------------------------------------------------------------------- #
# Usage
# --------------------------------------------------------------------------- #

_DOCUMENTED_USAGE = {
    "input_tokens": 2048,
    "cache_read_input_tokens": 1800,
    "cache_creation_input_tokens": 248,
    "output_tokens": 503,
}


class TestUsage:
    async def test_the_documented_example(self):
        # Anthropic's input_tokens leaves out cache reads and writes;
        # Usage.input_tokens is the whole prompt with reads included.
        message = (await _parse(_message(*_text_block(0, "x"), usage=_DOCUMENTED_USAGE)))[-1].message
        assert message.usage == Usage(
            input_tokens=3848,
            output_tokens=503,
            cache_read_tokens=1800,
            cache_write_tokens=248,
            cost_usd=None,
        )

    async def test_price_usage_prices_each_part_once(self):
        message = (await _parse(_message(*_text_block(0, "x"), usage=_DOCUMENTED_USAGE)))[-1].message
        info = catalog.get_model_info("anthropic/claude-opus-5-5")
        assert (info.input_price_per_mtok, info.cache_read_price_per_mtok) == (4.0, 0.2)
        assert info.cache_write_price_per_mtok == 5.0
        expected = (
            2048 * 4.0 + 1800 * 0.2 + 248 * 5.0 + 503 * info.output_price_per_mtok
        ) / 1_000_000
        assert price_usage(message.usage, info) == pytest.approx(expected)

    async def test_message_delta_counts_replace_the_start(self):
        lines = _frame({
            "type": "message_start",
            "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 1}},
        })
        for frame in _text_block(0, "x"):
            lines += _frame(frame)
        lines += _frame({
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"input_tokens": 12, "output_tokens": 40},
        })
        lines += _frame({"type": "message_stop"})
        usage = (await _parse(lines))[-1].message.usage
        # Fields present in message_delta win; the read count carries over.
        assert usage == Usage(input_tokens=17, output_tokens=40, cache_read_tokens=5)

    async def test_null_counts_read_as_zero(self):
        usage = {"input_tokens": 3, "cache_read_input_tokens": None, "output_tokens": 2}
        message = (await _parse(_message(*_text_block(0, "x"), usage=usage)))[-1].message
        assert message.usage == Usage(input_tokens=3, output_tokens=2)


# --------------------------------------------------------------------------- #
# stream(): the request, HTTP errors and transport errors
# --------------------------------------------------------------------------- #


def _streaming(response=None, raise_exc=None, **kw):
    provider = _provider(**kw)
    provider._client = FakeClient(response=response, raise_exc=raise_exc)
    return provider


async def _stream(provider, messages=None, **kw):
    messages = [_user("hi")] if messages is None else messages
    return [e async for e in provider.stream("sys", messages, [], model="claude-x", **kw)]


def _error_body(error_type, message, **extra):
    error = {"type": error_type, "message": message, **extra}
    return json.dumps({"type": "error", "error": error, "request_id": "req_011"}).encode()


class TestStream:
    async def test_posts_to_messages_and_parses_the_stream(self):
        provider = _streaming(FakeStreamResponse(200, lines=_lines(_TEXT_ONLY)))
        events = await _stream(provider)
        assert provider._client.paths == ["/messages"]
        assert provider._client.bodies[0]["stream"] is True
        assert events[-1].message.text == "Hello world"

    async def test_the_keywords_reach_the_body(self):
        provider = _streaming(FakeStreamResponse(200, lines=_lines(_TEXT_ONLY)))
        await _stream(provider, reasoning_effort="high", thinking="adaptive", prompt_caching=True)
        body = provider._client.bodies[0]
        assert body["thinking"] == {"type": "adaptive"}
        assert body["output_config"] == {"effort": "high"}
        assert "cache_control" in json.dumps(body)

    async def test_a_prefill_is_refused_without_a_request(self):
        provider = _streaming(FakeStreamResponse(200, lines=_lines(_TEXT_ONLY)))
        messages = [_user("go"), AssistantMessage(content=[TextContent(text="Sure, ")])]
        events = await _stream(provider, messages)
        assert provider._client.bodies == []
        assert [type(e) for e in events] == [StreamError]
        assert events[0].message.stop_reason == "error"
        assert events[0].message.error_message == "HTTP 400: " + PREFILL_REFUSAL


class TestHttpErrors:
    async def _error_message(self, status, body, headers=None):
        provider = _streaming(FakeStreamResponse(status, body=body, headers=headers))
        events = await _stream(provider)
        assert [type(e) for e in events] == [StreamError]
        assert events[0].message.stop_reason == "error"
        return events[0].message.error_message

    async def test_401_is_scrubbed_of_the_key(self):
        body = _error_body("authentication_error", "invalid x-api-key sk-ant-test-key")
        text = await self._error_message(401, body)
        assert text.startswith('HTTP 401: {"type": "error"')
        assert "sk-ant-test-key" not in text
        assert "[redacted]" in text
        assert classify_error(text).is_auth_error
        assert _classify_native_error(text) == "error"

    async def test_the_body_is_capped(self):
        text = await self._error_message(400, _error_body("invalid_request_error", "x" * 2000))
        assert len(text) == len("HTTP 400: ") + 500

    async def test_429_carries_retry_after(self):
        body = _error_body(
            "rate_limit_error",
            "This request would exceed the rate limit for your organization of 30,000 "
            "input tokens per minute.",
        )
        text = await self._error_message(429, body, headers={"retry-after": "12"})
        assert text.endswith("; retry-after: 12")
        assert _extract_retry_after(text) == 12.0
        verdict = classify_error(text)
        assert verdict.is_rate_limit and verdict.retry_after == 12.0
        # An ordinary rate limit waits and retries; it does not reroute.
        assert _classify_native_error(text) == "transient_api_error"

    async def test_retry_after_survives_a_long_body(self):
        text = await self._error_message(
            429, _error_body("rate_limit_error", "y" * 2000), headers={"Retry-After": "7"}
        )
        assert _extract_retry_after(text) == 7.0

    async def test_no_retry_after_header_adds_nothing(self):
        text = await self._error_message(529, _error_body("overloaded_error", "Overloaded"))
        assert "retry-after" not in text
        verdict = classify_error(text)
        assert verdict.retryable and verdict.category == "transient" and verdict.status_code == 529
        assert _classify_native_error(text) == "transient_api_error"

    async def test_a_spend_cap_429_is_a_usage_limit(self):
        # The documented signal is `error.details.error_code`; the message text
        # is not documented, so this one names no limit of its own. It must
        # reroute to the fallback rather than retry against a closed account.
        body = _error_body(
            "rate_limit_error",
            "This request was rejected.",
            details={"error_code": "enforced_spend_limit_reached"},
        )
        text = await self._error_message(429, body)
        assert is_usage_limit_error(text)
        assert _classify_native_error(text) == "usage_limit"

    async def test_a_spend_cap_429_is_not_retried(self, monkeypatch):
        from istota.brain import native

        monkeypatch.setattr(native, "_API_RETRY_BASE_DELAY", 0)
        body = _error_body(
            "rate_limit_error",
            "This request was rejected.",
            details={"error_code": "enforced_spend_limit_reached"},
        )
        inner = _provider()
        inner._client = FakeClient(responses=[FakeStreamResponse(429, body=body)] * 4)
        provider = native._RetryingProvider(inner, abort=None)
        events = [e async for e in provider.stream("sys", [_user("hi")], [], model="claude-x")]
        assert isinstance(events[-1], StreamError)
        assert len(inner._client.bodies) == 1

    async def test_a_billing_402_is_a_usage_limit(self):
        text = await self._error_message(402, _error_body("billing_error", "Your credit balance is too low."))
        assert _classify_native_error(text) == "usage_limit"

    async def test_400_prompt_too_long_is_overflow(self):
        body = _error_body("invalid_request_error", "prompt is too long: 1048576 tokens > 1000000 maximum")
        text = await self._error_message(400, body)
        assert classify_error(text).is_context_overflow

    async def test_400_naming_a_signature_is_a_reasoning_rejection(self):
        body = _error_body(
            "invalid_request_error",
            "messages.1.content.0: Invalid `signature` in `thinking` block",
        )
        assert is_reasoning_rejection(await self._error_message(400, body))

    async def test_a_body_that_is_not_utf8_still_reports(self):
        text = await self._error_message(500, b"\xff\xfe broken")
        assert text.startswith("HTTP 500: ")


class TestTransportErrors:
    async def test_a_connect_error_is_one_stream_error(self):
        provider = _streaming(raise_exc=httpx.ConnectError("refused for sk-ant-test-key"))
        events = await _stream(provider)
        assert [type(e) for e in events] == [StreamError]
        message = events[0].message
        assert message.error_message.startswith("Connection error: ")
        assert "sk-ant-test-key" not in message.error_message
        assert _classify_native_error(message.error_message) == "transient_api_error"

    async def test_a_timeout_is_one_stream_error(self):
        provider = _streaming(raise_exc=httpx.ReadTimeout("read timed out"))
        events = await _stream(provider)
        assert [type(e) for e in events] == [StreamError]
        assert events[0].message.error_message.startswith("Connection error: ")


# --------------------------------------------------------------------------- #
# Round trip: the signature 400, and thinking across a compaction
# --------------------------------------------------------------------------- #


def _wire_blocks(body) -> list[dict]:
    return [block for message in body["messages"] for block in message["content"]]


def _thinking_on_the_wire(body) -> list[dict]:
    return [b for b in _wire_blocks(body) if b["type"] in ("thinking", "redacted_thinking")]


_SIGNATURE_REFUSAL = _error_body(
    "invalid_request_error",
    "messages.1.content.0: Invalid `signature` in `thinking` block. "
    "The block is bound to a different conversation.",
)


class TestRoundTripThroughTheRetryingProvider:
    """Two turns through `_RetryingProvider` over the real provider.

    The second request replays the first turn's signed thinking block and is
    refused with a 400 naming the signature. It is sent once more with replay
    off, which drops both the block and the `thinking` field, and replay
    stays off for the rest of the attempt.
    """

    async def test_a_signature_400_is_reissued_once_without_thinking(self):
        from istota.brain.native import _RetryingProvider

        tool_turn = _message(
            *_thinking_block(0, "", "sig-turn-1"),
            *_tool_block(1, "toolu_1", "Read", '{"file_path": "a.txt"}'),
            stop_reason="tool_use",
        )
        inner = _provider()
        inner._client = FakeClient(responses=[
            FakeStreamResponse(200, lines=tool_turn),
            FakeStreamResponse(400, body=_SIGNATURE_REFUSAL),
            FakeStreamResponse(200, lines=_message(*_text_block(0, "done"))),
            FakeStreamResponse(200, lines=_message(*_text_block(0, "again"))),
        ])
        disabled: list[str] = []
        provider = _RetryingProvider(
            inner, abort=None, on_feature_disabled=lambda name, _msg: disabled.append(name)
        )

        async def _turn(messages):
            return [
                e async for e in provider.stream(
                    "sys", messages, [_tool()], model="claude-x", thinking="adaptive"
                )
            ]

        first = (await _turn([_user("read a.txt")]))[-1]
        assert isinstance(first, StreamDone)
        messages = [
            _user("read a.txt"),
            first.message,
            ToolResultMessage(tool_call_id="toolu_1", content=[TextContent(text="contents")]),
        ]
        second = await _turn(messages)

        # The refusal never reached the caller: one answer, from the re-issue.
        assert [type(e) for e in second if isinstance(e, (StreamDone, StreamError))] == [StreamDone]
        assert second[-1].message.text == "done"
        assert disabled == ["reasoning"]

        bodies = inner._client.bodies
        assert len(bodies) == 3
        opening, refused, reissued = bodies
        assert opening["thinking"] == {"type": "adaptive"}
        # The refused request carried the block verbatim, and the field.
        assert refused["thinking"] == {"type": "adaptive"}
        assert _thinking_on_the_wire(refused) == [
            {"type": "thinking", "thinking": "", "signature": "sig-turn-1"}
        ]
        # The re-issue carries neither, and keeps the rest of the turn.
        assert "thinking" not in reissued
        assert _thinking_on_the_wire(reissued) == []
        assert [b["id"] for b in _wire_blocks(reissued) if b["type"] == "tool_use"] == ["toolu_1"]
        assert [b["tool_use_id"] for b in _wire_blocks(reissued) if b["type"] == "tool_result"] == [
            "toolu_1"
        ]

        # Off for the rest of the attempt, with no second refusal needed.
        third = await _turn([*messages, second[-1].message, _user("once more")])
        assert third[-1].message.text == "again"
        assert len(bodies) == 4
        assert "thinking" not in bodies[3]
        assert _thinking_on_the_wire(bodies[3]) == []
        assert disabled == ["reasoning"]


def _bulky_thinking_turn() -> list[str]:
    return _message(
        *_thinking_block(0, "", "sig-before-the-cut"),
        *_text_block(1, "z" * 20_000),
        *_tool_block(2, "toolu_1", "Write", '{"file_path": "out.txt", "content": "hi"}'),
        stop_reason="tool_use",
        # Output-side, so it trips the threshold without reading as a prefix
        # no cut can free (ISSUE-1321).
        usage={"input_tokens": 20, "output_tokens": 10_000},
    )


@pytest.mark.usefixtures("_no_tool_server")
class TestThinkingAcrossACompaction:
    """A proactive cut through `NativeBrain` over the real provider.

    The first turn's signed block sits in the kept tail. Sent after the cut it
    is the 400 a preserved-thinking model answers with, so the request after
    the summary must carry no thinking block. The control patches the
    provider's binding off and shows the block would otherwise be sent.
    """

    def _run(self, tmp_path):
        from istota.brain import BrainRequest
        from istota.brain.native import NativeBrain
        from istota.config import NativeBrainConfig

        inner = _provider()
        inner._client = FakeClient(responses=[
            FakeStreamResponse(200, lines=_bulky_thinking_turn()),
            FakeStreamResponse(200, lines=_message(*_text_block(0, "## Goal\nwrite a file"))),
            FakeStreamResponse(200, lines=_message(
                *_text_block(0, "done"), usage={"input_tokens": 20, "output_tokens": 5}
            )),
        ])
        brain = NativeBrain(
            NativeBrainConfig(
                model="claude-x", context_window=12_000, compaction_keep_recent_tokens=3000
            ),
            provider=inner,
        )
        result = brain.execute(BrainRequest(
            prompt="write a file",
            allowed_tools=["Write"],
            cwd=tmp_path,
            env={},
            timeout_seconds=30,
            model="claude-x",
        ))
        assert result.success is True, result.result_text
        bodies = inner._client.bodies
        assert len(bodies) == 3
        summary, after = bodies[1], bodies[2]
        assert "tools" not in summary
        assert "[Summary of earlier conversation]" in json.dumps(after["messages"])
        assert [b["id"] for b in _wire_blocks(after) if b["type"] == "tool_use"] == ["toolu_1"]
        return after

    def test_the_request_after_the_cut_carries_no_thinking(self, tmp_path):
        after = self._run(tmp_path)
        assert _thinking_on_the_wire(after) == []

    def test_control_an_unbound_provider_would_send_the_signed_block(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(AnthropicMessagesProvider, "reasoning_bound_to_prefix", False)
        after = self._run(tmp_path)
        assert _thinking_on_the_wire(after) == [
            {"type": "thinking", "thinking": "", "signature": "sig-before-the-cut"}
        ]
