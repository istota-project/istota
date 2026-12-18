"""Anthropic Messages API provider: the request side.

Request bodies are built directly (`_build_request`) and read as plain data;
no socket is opened. The breakpoint cases mirror `test_prompt_caching.py`'s
`TestBreakpointPolicy` and `TestCacheTtl` for the Messages shapes.
"""

import json

import pytest

from istota.llm import catalog
from istota.llm.anthropic_messages import (
    ANTHROPIC_THINKING_SOURCE,
    ANTHROPIC_VERSION,
    PREFILL_REFUSAL,
    AnthropicMessagesProvider,
    PrefillRefused,
)
from istota.llm.openai_compat import NO_VISION_TOOL_IMAGE_NOTE, scrub_secret
from istota.llm.types import (
    AssistantMessage,
    ImageContent,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolParameter,
    ToolResultMessage,
    ToolSchema,
    UserMessage,
)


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
