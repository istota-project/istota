"""Stage 1 — reasoning/effort budgets for the native brain.

Three sub-changes:
- ``reasoning_effort`` plumbed into the OpenAI-compatible request body, sent as
  the brain gives it.
- The clamp in ``NativeBrain`` (`brain._resolve.clamp_effort`): effort is
  forwarded only when the target model has reasoning, otherwise dropped (no
  ``reasoning_effort`` reaches the provider) so a non-reasoning endpoint never
  400s; ``xhigh`` / ``max`` reach the wire only where the model's
  ``effort_map`` names them and clamp to ``high`` elsewhere, which is what the
  provider's retired fold sent.
- Extended-thinking deltas (``reasoning_content`` / ``reasoning``) parsed into a
  ``ThinkingContent`` block that never leaks into ``result_text``.
"""


from istota.brain.native import NativeBrain
from istota.config import NativeBrainConfig
from istota.llm.openai_compat import OpenAICompatibleProvider
from istota.llm.provider import StreamDone, TextDelta
from istota.llm.types import (
    AssistantMessage,
    TextContent,
    ThinkingContent,
    Usage,
)

from ._mock_provider import MockProvider


async def _aiter(lines):
    for line in lines:
        yield line


def _provider():
    return OpenAICompatibleProvider(api_key="sk-test", base_url="https://x/v1")


def _req(prompt, cwd, model="claude-sonnet-4-6", effort=""):
    from istota.brain import BrainRequest

    return BrainRequest(
        prompt=prompt,
        allowed_tools=[],
        cwd=cwd,
        env={},
        timeout_seconds=30,
        model=model,
        effort=effort,
    )


class TestRequestBodyEffort:
    def test_reasoning_effort_added_when_passed(self):
        body = _provider()._build_chat_completion_request(
            "", [], [], "m", 100, reasoning_effort="high"
        )
        assert body["reasoning_effort"] == "high"

    def test_reasoning_effort_omitted_when_none(self):
        body = _provider()._build_chat_completion_request("", [], [], "m", 100)
        assert "reasoning_effort" not in body

    def test_reasoning_effort_omitted_when_empty(self):
        body = _provider()._build_chat_completion_request(
            "", [], [], "m", 100, reasoning_effort=""
        )
        assert "reasoning_effort" not in body

    def test_low_medium_high_pass_through(self):
        for tier in ("low", "medium", "high"):
            body = _provider()._build_chat_completion_request(
                "", [], [], "m", 100, reasoning_effort=tier
            )
            assert body["reasoning_effort"] == tier

    def test_the_provider_no_longer_folds_what_the_brain_clamped(self):
        # The brain sends `xhigh` only for a model whose `effort_map` names it,
        # so the provider passes it on rather than folding it to `high`.
        for wire in ("xhigh", "max", "budget-max"):
            body = _provider()._build_chat_completion_request(
                "", [], [], "m", 100, reasoning_effort=wire
            )
            assert body["reasoning_effort"] == wire


class TestThinkingParse:
    async def _collect(self, lines, model="m"):
        return [e async for e in _provider()._parse_sse_lines(_aiter(lines), model)]

    async def test_reasoning_content_folds_into_thinking_block(self):
        lines = [
            'data: {"choices":[{"delta":{"reasoning_content":"Let me think. "}}]}',
            'data: {"choices":[{"delta":{"reasoning_content":"Step two."}}]}',
            'data: {"choices":[{"delta":{"content":"The answer is 42."}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]
        done = (await self._collect(lines))[-1]
        assert isinstance(done, StreamDone)
        thinking = [c for c in done.message.content if isinstance(c, ThinkingContent)]
        assert len(thinking) == 1
        assert thinking[0].thinking == "Let me think. Step two."
        # the visible answer is unchanged, and excludes the thinking
        assert done.message.text == "The answer is 42."

    async def test_reasoning_alias_field_also_parsed(self):
        lines = [
            'data: {"choices":[{"delta":{"reasoning":"hmm"}}]}',
            'data: {"choices":[{"delta":{"content":"ok"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]
        done = (await self._collect(lines))[-1]
        thinking = [c for c in done.message.content if isinstance(c, ThinkingContent)]
        assert thinking and thinking[0].thinking == "hmm"

    async def test_thinking_not_emitted_as_text_delta(self):
        lines = [
            'data: {"choices":[{"delta":{"reasoning_content":"secret reasoning"}}]}',
            'data: {"choices":[{"delta":{"content":"visible"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]
        events = await self._collect(lines)
        text_deltas = [e.text for e in events if isinstance(e, TextDelta)]
        assert "visible" in text_deltas
        assert "secret reasoning" not in text_deltas

    async def test_no_thinking_block_when_absent(self):
        lines = [
            'data: {"choices":[{"delta":{"content":"plain"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]
        done = (await self._collect(lines))[-1]
        assert not any(isinstance(c, ThinkingContent) for c in done.message.content)

    async def test_thinking_block_precedes_text(self):
        lines = [
            'data: {"choices":[{"delta":{"reasoning_content":"r"}}]}',
            'data: {"choices":[{"delta":{"content":"t"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]
        done = (await self._collect(lines))[-1]
        assert isinstance(done.message.content[0], ThinkingContent)


class TestCapabilityGate:
    def teardown_method(self):
        from istota.llm.catalog import set_model_overrides

        set_model_overrides({})

    def _brain(self, provider, model, effort, tmp_path, *, supports_thinking=False):
        # Capability now comes from config (model_overrides), not a bundled
        # catalog — declare thinking support explicitly where the test needs it.
        overrides = {model: {"supports_thinking": True}} if supports_thinking else {}
        config = NativeBrainConfig(model=model, model_overrides=overrides)
        from istota.llm.catalog import set_model_overrides

        set_model_overrides(overrides)
        brain = NativeBrain(config, provider=provider)
        return brain.execute(_req("hi", tmp_path, model=model, effort=effort))

    def test_effort_forwarded_on_thinking_model(self, tmp_path):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        self._brain(provider, "claude-sonnet-4-6", "high", tmp_path, supports_thinking=True)
        assert provider.calls[0]["reasoning_effort"] == "high"

    def test_xhigh_is_clamped_to_high_by_the_brain(self, tmp_path):
        # A model with reasoning and no `effort_map` tops out at `high`: the
        # brain clamps, so the wire carries what the old provider fold sent.
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        self._brain(provider, "claude-sonnet-4-6", "xhigh", tmp_path, supports_thinking=True)
        assert provider.calls[0]["reasoning_effort"] == "high"

    def test_max_is_clamped_to_high_by_the_brain(self, tmp_path):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        self._brain(provider, "claude-sonnet-4-6", "max", tmp_path, supports_thinking=True)
        assert provider.calls[0]["reasoning_effort"] == "high"

    def test_effort_dropped_on_non_thinking_model(self, tmp_path):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        # unknown to the catalog + no override → conservative default (no thinking)
        self._brain(provider, "claude-haiku-4-5", "high", tmp_path)
        assert provider.calls[0]["reasoning_effort"] is None

    def test_effort_dropped_on_unknown_model(self, tmp_path):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        self._brain(provider, "qwen-local", "high", tmp_path)
        assert provider.calls[0]["reasoning_effort"] is None

    def test_no_effort_means_none_forwarded(self, tmp_path):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        self._brain(provider, "claude-sonnet-4-6", "", tmp_path)
        assert provider.calls[0]["reasoning_effort"] is None

    def test_config_effort_used_when_request_effort_empty(self, tmp_path):
        from istota.llm.catalog import set_model_overrides

        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        overrides = {"claude-sonnet-4-6": {"supports_thinking": True}}
        set_model_overrides(overrides)
        config = NativeBrainConfig(
            model="claude-sonnet-4-6", effort="medium", model_overrides=overrides
        )
        brain = NativeBrain(config, provider=provider)
        brain.execute(_req("hi", tmp_path, model="claude-sonnet-4-6", effort=""))
        assert provider.calls[0]["reasoning_effort"] == "medium"


def _ok_turn():
    return AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")


class TestAdaptiveThinking:
    """The brain decides `thinking` from the model's catalogue record
    (`ModelInfo.adaptive_thinking`) and passes it beside the effort. The
    provider never looks the model up itself."""

    def teardown_method(self):
        from istota.llm.catalog import set_model_overrides

        set_model_overrides({})

    def _run(self, model, effort, tmp_path, *, spec_id="anthropic", kind="anthropic"):
        from istota.llm.providers import ProviderSpec

        provider = MockProvider([_ok_turn()])
        spec = ProviderSpec(id=spec_id, kind=kind, base_url="https://api.anthropic.com")
        brain = NativeBrain(
            NativeBrainConfig(model=model, effort=effort), provider=provider, spec=spec
        )
        result = brain.execute(_req("hi", tmp_path, model=model, effort=effort))
        return provider.calls[0], result

    def test_an_adaptive_model_gets_thinking_and_its_effort(self, tmp_path):
        from istota.brain.claude_code import OPUS

        call, result = self._run(OPUS, "high", tmp_path)
        assert call["thinking"] == "adaptive"
        assert call["reasoning_effort"] == "high"
        assert result.effort_used == "high"

    def test_thinking_does_not_wait_on_an_effort(self, tmp_path):
        # The CLI turns adaptive thinking on whatever the effort, and the
        # harness compares the two brains.
        from istota.brain.claude_code import OPUS

        call, _ = self._run(OPUS, "", tmp_path)
        assert call["thinking"] == "adaptive"
        assert call["reasoning_effort"] is None

    def test_a_4_5_model_gets_its_effort_and_no_thinking(self, tmp_path):
        # Opus 4.5 thinks only with a budget and refuses adaptive with a 400.
        call, _ = self._run("claude-opus-4-5", "high", tmp_path)
        assert call["thinking"] is None
        assert call["reasoning_effort"] == "high"

    def test_haiku_4_5_gets_neither(self, tmp_path):
        call, result = self._run("claude-haiku-4-5", "high", tmp_path)
        assert call["thinking"] is None
        assert call["reasoning_effort"] is None
        assert result.effort_used == ""

    def test_a_model_the_catalogue_lacks_gets_no_thinking(self, tmp_path):
        call, _ = self._run("qwen-local", "high", tmp_path, spec_id="local", kind="openai_compat")
        assert call["thinking"] is None
        assert call["reasoning_effort"] is None

    def test_a_bare_claude_id_on_another_provider_gets_no_thinking(self, tmp_path):
        # Not the shipped record: `_DEFAULT`, as for the effort.
        from istota.brain.claude_code import OPUS

        call, _ = self._run(OPUS, "high", tmp_path, spec_id="gateway", kind="anthropic")
        assert call["thinking"] is None


class TestRetryingProviderForwardsThinking:
    """`_RetryingProvider` forwards `thinking` only when it is set, as it does
    `prompt_caching`, so a provider double that takes no such keyword works."""

    async def _drain(self, inner, **kw):
        from istota.brain.native import _RetryingProvider

        return [e async for e in _RetryingProvider(inner, None).stream("", [], [], **kw)]

    async def test_set_is_forwarded(self):
        inner = MockProvider([_ok_turn()])
        await self._drain(inner, thinking="adaptive")
        assert inner.calls[0]["thinking"] == "adaptive"

    async def test_unset_reaches_a_double_without_the_keyword(self):
        class _NoThinking:
            async def stream(
                self, system_prompt, messages, tools, *, model="", max_tokens=16384,
                reasoning_effort=None, render_tool_images=False,
            ):
                yield StreamDone(message=_ok_turn())

        events = await self._drain(_NoThinking(), thinking=None)
        assert isinstance(events[-1], StreamDone)


class TestThinkingExcludedFromResult:
    def test_result_text_excludes_thinking_end_to_end(self, tmp_path):
        # An assistant turn carrying both a ThinkingContent and TextContent must
        # surface only the text as the result.
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[
                        ThinkingContent(thinking="internal monologue"),
                        TextContent(text="The visible answer."),
                    ],
                    usage=Usage(input_tokens=10, output_tokens=5),
                    stop_reason="end_turn",
                )
            ]
        )
        config = NativeBrainConfig(model="claude-sonnet-4-6")
        result = NativeBrain(config, provider=provider).execute(
            _req("q", tmp_path, model="claude-sonnet-4-6")
        )
        assert result.result_text == "The visible answer."
        assert "internal monologue" not in result.result_text
