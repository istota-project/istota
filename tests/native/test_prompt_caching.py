"""Opt-in prompt caching for the OpenAI-compatible provider.

Anthropic / OpenRouter honor ``cache_control: {"type": "ephemeral"}``
breakpoints on message content blocks. The native brain's large stable prefix
is the system message plus the first user message (the composed prompt), so we
mark those when caching is enabled. Default off — a plain OpenAI / local
endpoint that doesn't understand the field is never sent it.
"""

from istota.llm.openai_compat import OpenAICompatibleProvider
from istota.llm.types import TextContent, UserMessage


def _provider(prompt_caching=False):
    return OpenAICompatibleProvider(
        api_key="k", base_url="https://x/v1", prompt_caching=prompt_caching
    )


def _user(text):
    return UserMessage(content=[TextContent(text=text)])


def _cache_control_blocks(body):
    found = []
    for m in body["messages"]:
        content = m.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and "cache_control" in block:
                    found.append((m["role"], block))
    return found


class TestCachingOff:
    def test_no_cache_control_by_default(self):
        body = _provider(False)._build_chat_completion_request(
            "you are helpful", [_user("hello")], [], "m", 100
        )
        assert _cache_control_blocks(body) == []
        # system stays a plain string when caching is off
        assert body["messages"][0]["content"] == "you are helpful"


class TestMarkedModels:
    """An OpenRouter provider marks only the models that need a mark."""

    def _body(self, model, **settings):
        from istota.llm import make_provider
        from istota.llm.providers import ProviderSpec, resolve_compat

        url = "https://openrouter.ai/api/v1"
        provider = make_provider(ProviderSpec(
            id="openrouter", kind="openrouter", base_url=url,
            compat=resolve_compat("openrouter", url, settings),
        ))
        return provider._build_chat_completion_request("sys", [_user("hi")], [], model, 100)

    def test_a_model_that_needs_marks_gets_them(self):
        assert _cache_control_blocks(self._body("anthropic/claude-sonnet-4.6"))

    def test_a_model_that_caches_by_itself_gets_none(self):
        body = self._body("deepseek/deepseek-v4")
        assert _cache_control_blocks(body) == []
        assert body["messages"][0]["content"] == "sys"

    def test_an_explicit_true_marks_every_model(self):
        assert _cache_control_blocks(self._body("deepseek/deepseek-v4", prompt_caching=True))

    def test_an_explicit_false_marks_none(self):
        body = self._body("anthropic/claude-sonnet-4.6", prompt_caching=False)
        assert _cache_control_blocks(body) == []


class TestCachingOn:
    def test_system_message_marked(self):
        body = _provider(True)._build_chat_completion_request(
            "big system prompt", [_user("hi")], [], "m", 100
        )
        sys_msg = body["messages"][0]
        assert sys_msg["role"] == "system"
        assert isinstance(sys_msg["content"], list)
        assert sys_msg["content"][-1]["cache_control"] == {"type": "ephemeral"}
        assert sys_msg["content"][-1]["text"] == "big system prompt"

    def test_first_user_message_marked(self):
        body = _provider(True)._build_chat_completion_request(
            "", [_user("the big composed prompt")], [], "m", 100
        )
        roles = [r for r, _ in _cache_control_blocks(body)]
        assert "user" in roles

    def test_first_and_rolling_user_marked(self):
        # New policy: the first user message (stable prefix) AND the last message
        # (rolling breakpoint) are both marked. With two user messages those are
        # distinct, so there are two user breakpoints.
        body = _provider(True)._build_chat_completion_request(
            "", [_user("first"), _user("second")], [], "m", 100
        )
        marked = _cache_control_blocks(body)
        user_texts = sorted(b["text"] for r, b in marked if r == "user")
        assert user_texts == ["first", "second"]

    def test_no_system_when_empty(self):
        body = _provider(True)._build_chat_completion_request(
            "", [_user("hi")], [], "m", 100
        )
        assert body["messages"][0]["role"] == "user"


def _count_breakpoints(body):
    n = 0
    for m in body["messages"]:
        content = m.get("content")
        if isinstance(content, list):
            n += sum(
                1 for b in content if isinstance(b, dict) and "cache_control" in b
            )
    for t in body.get("tools", []):
        fn = t.get("function") if isinstance(t, dict) else None
        if isinstance(fn, dict) and "cache_control" in fn:
            n += 1
    return n


_CC = {"type": "ephemeral"}


class TestBreakpointPolicy:
    def test_tool_defs_breakpoint_on_last_tool(self):
        wire = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": [{"type": "text", "text": "u"}]},
        ]
        tools_wire = [
            {"type": "function", "function": {"name": "A"}},
            {"type": "function", "function": {"name": "B"}},
        ]
        OpenAICompatibleProvider._apply_cache_breakpoints(wire, tools_wire)
        assert tools_wire[-1]["function"]["cache_control"] == _CC
        assert "cache_control" not in tools_wire[0]["function"]

    def test_system_first_user_and_rolling_marked(self):
        wire = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": [{"type": "text", "text": "first"}]},
            {"role": "assistant", "content": "a"},
            {"role": "user", "content": [{"type": "text", "text": "latest"}]},
        ]
        OpenAICompatibleProvider._apply_cache_breakpoints(wire, None)
        assert wire[0]["content"][-1]["cache_control"] == _CC  # system
        assert wire[1]["content"][-1]["cache_control"] == _CC  # first user
        assert wire[3]["content"][-1]["cache_control"] == _CC  # rolling (last msg)

    def test_rolling_moves_to_latest_message_each_turn(self):
        msgs_turn1 = [_user("first")]
        _provider(True)._build_chat_completion_request(
            "sys", msgs_turn1, [], "m", 100
        )
        # Turn 2 appends an assistant + a new user message; the rolling
        # breakpoint should now sit on the newest message, not the first user.
        from istota.llm.types import AssistantMessage, TextContent

        msgs_turn2 = [
            _user("first"),
            AssistantMessage(content=[TextContent(text="reply")]),
            _user("second"),
        ]
        body2 = _provider(True)._build_chat_completion_request(
            "sys", msgs_turn2, [], "m", 100
        )
        last2 = body2["messages"][-1]
        assert last2["content"][-1]["text"] == "second"
        assert last2["content"][-1]["cache_control"] == _CC

    def test_never_more_than_four_breakpoints(self):
        from istota.llm.types import AssistantMessage, TextContent, ToolParameter, ToolSchema

        msgs = [_user(f"u{i}") for i in range(8)]
        # interleave assistants so the wire is long
        wired = []
        for i, m in enumerate(msgs):
            wired.append(m)
            wired.append(AssistantMessage(content=[TextContent(text=f"a{i}")]))
        tools = [
            ToolSchema(name=f"T{i}", description="d", parameters=[
                ToolParameter(name="x", type="string")
            ])
            for i in range(5)
        ]
        body = _provider(True)._build_chat_completion_request("sys", wired, tools, "m", 100)
        assert _count_breakpoints(body) <= 4


class TestCacheWriteAccounting:
    async def test_cache_creation_input_tokens_captured(self):
        async def _aiter(lines):
            for line in lines:
                yield line

        p = OpenAICompatibleProvider(api_key="k", base_url="https://x/v1")
        lines = [
            'data: {"choices":[{"delta":{"content":"x"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":100,"completion_tokens":2,'
            '"prompt_tokens_details":{"cached_tokens":40},'
            '"cache_creation_input_tokens":60}}',
            "data: [DONE]",
        ]
        events = [e async for e in p._parse_sse_lines(_aiter(lines), "m")]
        usage = events[-1].message.usage
        assert usage.cache_read_tokens == 40
        assert usage.cache_write_tokens == 60


class TestPerRequestOverride:
    """A compaction summary is a one-off prompt: no cache write is ever read."""

    def test_false_on_the_request_beats_a_caching_provider(self):
        body = _provider(True)._build_chat_completion_request(
            "sys", [_user("hi")], [], "m", 100, prompt_caching=False
        )
        assert _cache_control_blocks(body) == []

    def test_none_on_the_request_keeps_the_provider_setting(self):
        body = _provider(True)._build_chat_completion_request(
            "sys", [_user("hi")], [], "m", 100, prompt_caching=None
        )
        assert _cache_control_blocks(body) != []

    async def test_a_summary_request_on_the_wire_carries_no_cache_control(self):
        # The real seam: compaction through the brain's retrying wrapper into
        # a caching provider, with the request body read off the transport.
        import json

        import httpx

        from istota.brain.native import _RetryingProvider
        from istota.session.compaction import compact_messages

        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            sse = (
                'data: {"choices":[{"delta":{"content":"## Goal\\nx"}}]}\n\n'
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                '"usage":{"prompt_tokens":50,"completion_tokens":5}}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, text=sse)

        p = _provider(True)
        p._client = httpx.AsyncClient(
            base_url="https://x/v1", transport=httpx.MockTransport(handler)
        )
        outcome = await compact_messages(
            [_user("hello"), _user("again")],
            None,
            None,
            _RetryingProvider(p, None),
            "m",
            lambda msgs: list(msgs),
        )
        await p.aclose()
        assert outcome.ok is True
        assert outcome.usage.input_tokens == 50
        assert len(bodies) == 1
        assert "cache_control" not in json.dumps(bodies[0])


def _all_cache_controls(body) -> list[dict]:
    found = [block["cache_control"] for _, block in _cache_control_blocks(body)]
    for t in body.get("tools", []):
        fn = t.get("function") if isinstance(t, dict) else None
        if isinstance(fn, dict) and "cache_control" in fn:
            found.append(fn["cache_control"])
    return found


def _ttl_provider(ttl, **kw):
    return OpenAICompatibleProvider(
        api_key="k", base_url="https://x/v1", prompt_caching=True, prompt_cache_ttl=ttl, **kw
    )


def _a_tool():
    from istota.llm.types import ToolParameter, ToolSchema

    return ToolSchema(
        name="Read",
        description="read",
        parameters=[ToolParameter(name="p", type="string", description="path")],
    )


class TestCacheTtl:
    """Stage 5: `prompt_cache_ttl = "1h"` marks every breakpoint with the TTL."""

    def _body(self, provider, **kw):
        from istota.llm.types import AssistantMessage

        msgs = [_user("first"), AssistantMessage(content=[TextContent(text="a")]), _user("last")]
        return provider._build_chat_completion_request(
            "sys", msgs, [_a_tool()], "m", 100, **kw
        )

    def test_1h_on_every_breakpoint(self):
        controls = _all_cache_controls(self._body(_ttl_provider("1h")))
        # tools, system, first user, rolling
        assert len(controls) == 4
        assert all(cc == {"type": "ephemeral", "ttl": "1h"} for cc in controls)

    def test_5m_writes_the_bare_ephemeral_marker(self):
        controls = _all_cache_controls(self._body(_ttl_provider("5m")))
        assert len(controls) == 4
        assert all(cc == {"type": "ephemeral"} for cc in controls)

    def test_an_unknown_ttl_warns_and_runs_as_5m(self, caplog):
        caplog.set_level("WARNING", logger="istota.llm.openai_compat")
        provider = _ttl_provider("2h")
        assert provider.prompt_cache_ttl == "5m"
        assert any("prompt_cache_ttl" in r.message for r in caplog.records)
        controls = _all_cache_controls(self._body(provider))
        assert controls and all(cc == {"type": "ephemeral"} for cc in controls)

    def test_a_summary_request_carries_no_breakpoint_at_1h(self):
        import json

        body = self._body(_ttl_provider("1h"), prompt_caching=False)
        assert "cache_control" not in json.dumps(body)
        assert '"ttl"' not in json.dumps(body)


class TestCacheAffinityKey:
    """Stage 5: `prompt_cache_key` on the body, only when the provider has it on."""

    def test_sent_when_on_and_given(self):
        p = OpenAICompatibleProvider(api_key="k", base_url="https://x/v1", prompt_cache_key=True)
        body = p._build_chat_completion_request(
            "sys", [_user("hi")], [], "m", 100, cache_affinity_key="abc123"
        )
        assert body["prompt_cache_key"] == "abc123"

    def test_not_sent_when_off(self):
        p = OpenAICompatibleProvider(api_key="k", base_url="https://x/v1", prompt_cache_key=False)
        body = p._build_chat_completion_request(
            "sys", [_user("hi")], [], "m", 100, cache_affinity_key="abc123"
        )
        assert "prompt_cache_key" not in body

    def test_not_sent_without_a_key(self):
        p = OpenAICompatibleProvider(api_key="k", base_url="https://x/v1", prompt_cache_key=True)
        body = p._build_chat_completion_request("sys", [_user("hi")], [], "m", 100)
        assert "prompt_cache_key" not in body

    async def test_a_summary_request_carries_the_attempts_key(self):
        # The real seam: compaction through the retrying wrapper, which holds
        # the attempt's key, into a provider with the key on.
        import json

        import httpx

        from istota.brain.native import _RetryingProvider
        from istota.session.compaction import compact_messages

        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            sse = (
                'data: {"choices":[{"delta":{"content":"## Goal\\nx"}}]}\n\n'
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, text=sse)

        p = OpenAICompatibleProvider(
            api_key="k", base_url="https://x/v1", prompt_caching=True, prompt_cache_key=True
        )
        p._client = httpx.AsyncClient(
            base_url="https://x/v1", transport=httpx.MockTransport(handler)
        )
        outcome = await compact_messages(
            [_user("hello"), _user("again")],
            None,
            None,
            _RetryingProvider(p, None, cache_affinity_key="attempt-key"),
            "m",
            lambda msgs: list(msgs),
        )
        await p.aclose()
        assert outcome.ok is True
        assert bodies[0]["prompt_cache_key"] == "attempt-key"
        assert "cache_control" not in json.dumps(bodies[0])
