"""Context compaction: thresholds, cut points, incremental summaries.

The last two classes are the ISSUE-375 regression: a forced proactive cut
through ``NativeBrain.execute``, proving Istota's standing instructions are
supplied again on the far side of it because they live in
``AgentContext.system_prompt`` rather than at index 0 of ``ctx.messages``.
"""

import json

import pytest

from istota.llm.anthropic_messages import ANTHROPIC_THINKING_SOURCE
from istota.llm.types import (
    AssistantMessage,
    ImageContent,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from istota.session.compaction import (
    _msg_tokens,
    _serialize_for_summary,
    compact_messages,
    derive_keep_recent_tokens,
    derive_reserve_tokens,
    estimate_context_tokens,
    find_cut_point,
    find_image_message,
    fit_cut_point,
    fit_keep_recent_tokens,
    fixed_prefix_ceiling,
    measure_fixed_prefix,
    measure_token_density,
    plan_image_pin,
    should_compact,
    strip_reasoning,
    summary_allowance_tokens,
)
from istota.session.messages import CompactionDetails, CompactionSummaryMessage


def _user(text: str) -> UserMessage:
    return UserMessage(content=[TextContent(text=text)])


def _assistant(text: str, usage: Usage | None = None) -> AssistantMessage:
    return AssistantMessage(
        content=[TextContent(text=text)],
        usage=usage or Usage(),
        stop_reason="end_turn",
    )


class TestShouldCompact:
    def test_below_threshold(self):
        assert should_compact(100_000, 200_000, reserve_tokens=16384) is False

    def test_above_threshold(self):
        assert should_compact(190_000, 200_000, reserve_tokens=16384) is True


class TestEstimateContextTokens:
    def test_uses_last_usage_plus_trailing(self):
        msgs = [
            _user("x" * 4000),
            _assistant("done", usage=Usage(input_tokens=5000, output_tokens=100)),
            _user("y" * 400),  # ~100 tokens trailing
        ]
        total, idx = estimate_context_tokens(msgs)
        assert idx == 1
        assert total == pytest.approx(5200, abs=5)  # 5100 usage + ~100 trailing

    def test_cached_reads_count_once_in_the_context_size(self):
        # ISSUE-1165: input_tokens already holds the cache reads, so a 100k
        # prompt with 90k cached is a 100k context, not 190k.
        msgs = [
            _user("x" * 400),
            _assistant(
                "done",
                usage=Usage(input_tokens=100_000, output_tokens=500, cache_read_tokens=90_000),
            ),
        ]
        total, idx = estimate_context_tokens(msgs)
        assert idx == 1
        assert total == 100_500
        assert not should_compact(total, 200_000, 16384)

    def test_no_usage_falls_back_to_heuristic(self):
        msgs = [_user("a" * 400), _user("b" * 400)]
        total, idx = estimate_context_tokens(msgs)
        assert idx is None
        assert total == pytest.approx(200, abs=10)

    def test_error_message_usage_ignored(self):
        msgs = [
            _user("x" * 400),
            AssistantMessage(
                content=[TextContent(text="boom")],
                usage=Usage(input_tokens=9999),
                stop_reason="error",
            ),
        ]
        _total, idx = estimate_context_tokens(msgs)
        assert idx is None  # error-turn usage is unreliable

    def test_compaction_summary_counted(self):
        # NB-14: a CompactionSummaryMessage renders as a real user message but
        # was invisible to the estimate (no .content), so post-compaction
        # estimates ran low and later compactions fired late.
        summary = CompactionSummaryMessage(summary="s" * 4000)  # ~1000 tokens
        msgs = [summary, _user("y" * 400)]
        total, idx = estimate_context_tokens(msgs)
        assert idx is None  # no usable assistant usage → heuristic path
        assert total == pytest.approx(1100, abs=20)


class TestDerivedCompactionSizing:
    """NB-14: reserve/keep-recent scale with the model window so a small-window
    local model compacts sensibly instead of using the Anthropic-sized
    constants."""

    def test_large_window_matches_legacy_constants(self):
        assert derive_reserve_tokens(200_000) == 16384
        assert derive_keep_recent_tokens(200_000) == 20000

    def test_small_window_scales_down(self):
        assert derive_reserve_tokens(8000) == 2000
        assert derive_keep_recent_tokens(8000) == 4000
        # keep_recent must leave room below the window to actually shrink.
        assert derive_keep_recent_tokens(8000) < 8000 - derive_reserve_tokens(8000)

    @pytest.mark.parametrize(
        "window, cap, reserve",
        [
            (200_000, 0, 16384),
            (200_000, 8000, 16384),
            (128_000, 32000, 32000),
            (200_000, 32000, 32000),
            (1_000_000, 64000, 64000),
            # A quarter of a small window is already the reserve.
            (8000, 2000, 2000),
            (32_768, 8192, 8192),
        ],
    )
    def test_the_reserve_holds_the_output_cap(self, window, cap, reserve):
        assert derive_reserve_tokens(window, cap) == reserve

    @pytest.mark.parametrize(
        "window, cap, chars",
        [
            # Below the floor.
            (2000, 500, 8000),
            (8000, 2000, 20_000),
            (32_768, 8192, 81_920),
            (128_000, 32_000, 367_616),
            # Room to spare past the cap: three characters a token bounds it.
            (200_000, 32_000, 600_000),
            (1_000_000, 64_000, 3_000_000),
        ],
    )
    def test_the_summary_input_leaves_room_for_the_cap(self, window, cap, chars):
        from istota.brain.native import _compaction_input_chars

        assert _compaction_input_chars(window, cap) == chars

    def test_summary_counted_in_find_cut_point(self):
        # A big summary at the head must contribute tokens so the cut walk sees
        # it (it doesn't get cut — it's the head — but it must be measured).
        big_summary = CompactionSummaryMessage(summary="s" * 40000)  # ~10k tokens
        msgs = [big_summary, _user("a" * 4000), _assistant("b" * 4000)]
        # With a small keep_recent the tail is kept and the summary would be
        # cut only if measured; assert the walk terminates sensibly (no crash,
        # returns a valid index).
        cut = find_cut_point(msgs, keep_recent_tokens=2000)
        assert 0 <= cut <= len(msgs)


class TestFindCutPoint:
    def test_everything_fits_returns_zero(self):
        msgs = [_user("short"), _assistant("ok")]
        assert find_cut_point(msgs, keep_recent_tokens=20000) == 0

    def test_cuts_older_keeps_recent(self):
        # Each message ~2500 tokens; keep_recent=5000 keeps roughly the last 2-3.
        msgs = [_assistant("z" * 10000) for _ in range(10)]
        cut = find_cut_point(msgs, keep_recent_tokens=5000)
        assert 0 < cut < len(msgs)

    def test_never_cuts_at_tool_result(self):
        msgs = [
            _assistant("a" * 10000),
            AssistantMessage(
                content=[ToolCallContent(id="t1", name="Read", arguments={"file_path": "f"})],
                stop_reason="tool_use",
            ),
            ToolResultMessage(tool_call_id="t1", tool_name="Read", content=[TextContent(text="x" * 10000)]),
            _assistant("b" * 10000),
        ]
        cut = find_cut_point(msgs, keep_recent_tokens=4000)
        assert not isinstance(msgs[cut], ToolResultMessage) if cut < len(msgs) else True

    def test_keeps_at_least_newest_message(self):
        huge = _assistant("q" * 400_000)  # one message alone blows the budget
        msgs = [_assistant("a" * 1000), huge]
        cut = find_cut_point(msgs, keep_recent_tokens=20000)
        assert cut < len(msgs)  # the newest message survives

    def test_trailing_tool_result_only_backs_up_to_owning_call(self):
        # The newest turn is Assistant(tool_call) + ToolResult, and the budget
        # alone grabs only the result. The cut must back up to the owning
        # assistant message so the kept tail never begins with an orphaned
        # result (the old clamp-forward lost the result entirely).
        msgs = [
            _user("older"),
            _assistant("a" * 40_000),
            AssistantMessage(
                content=[ToolCallContent(id="t1", name="Read", arguments={"file_path": "f"})],
                stop_reason="tool_use",
            ),
            ToolResultMessage(
                tool_call_id="t1", tool_name="Read", content=[TextContent(text="x" * 200_000)]
            ),
        ]
        cut = find_cut_point(msgs, keep_recent_tokens=4000)
        assert 0 < cut < len(msgs)
        # Tail starts on the assistant message that owns the result, not the
        # result itself.
        assert isinstance(msgs[cut], AssistantMessage)
        assert msgs[cut].tool_calls and msgs[cut].tool_calls[0].id == "t1"
        # The result is preserved in the kept tail.
        assert any(isinstance(m, ToolResultMessage) for m in msgs[cut:])


def _to_llm(msgs):
    out = []
    for m in msgs:
        if hasattr(m, "role"):
            out.append(m)
    return out


class _SummaryProvider:
    """Yields a single text completion for the compaction summary call."""

    def __init__(self, text: str, usage: Usage | None = None, stop_reason: str = "end_turn"):
        self._text = text
        self._usage = usage or Usage()
        self._stop_reason = stop_reason
        self.calls = 0
        self.kwargs: list[dict] = []
        self.max_tokens: list[int] = []

    async def stream(self, system_prompt, messages, tools, *, model="", max_tokens=16384, **kw):
        from istota.llm.provider import StreamDone

        self.calls += 1
        self.max_tokens.append(max_tokens)
        self.kwargs.append(kw)
        yield StreamDone(
            message=AssistantMessage(
                content=[TextContent(text=self._text)],
                usage=self._usage,
                stop_reason=self._stop_reason,
            )
        )


class TestCompactMessages:
    @pytest.mark.asyncio
    async def test_generates_summary_text(self):
        provider = _SummaryProvider("## Goal\nDo the thing")
        msgs = [_user("please do the thing"), _assistant("working")]
        outcome = await compact_messages(msgs, None, None, provider, "m", _to_llm)
        assert outcome.ok is True
        assert outcome.error is None
        assert "Goal" in outcome.summary
        assert provider.calls == 1
        assert isinstance(outcome.details, CompactionDetails)

    @pytest.mark.asyncio
    async def test_the_summary_call_usage_is_returned(self):
        provider = _SummaryProvider(
            "summary", usage=Usage(input_tokens=900, output_tokens=60, cost_usd=0.002)
        )
        outcome = await compact_messages(
            [_user("hi"), _assistant("hello")], None, None, provider, "m", _to_llm
        )
        assert outcome.usage.input_tokens == 900
        assert outcome.usage.output_tokens == 60
        assert outcome.usage.cost_usd == 0.002

    @pytest.mark.asyncio
    @pytest.mark.parametrize("previous_summary", [None, "## Goal\nCollect words"])
    async def test_the_prompt_asks_for_collected_results_verbatim(self, previous_summary):
        # ISSUE-846: a summary that kept goal and progress but not the words
        # already read left the model listing them as unknown.
        provider = _SummaryProvider("summary")
        prompts: list[str] = []
        original = provider.stream

        async def _capturing(system_prompt, messages, tools, **kw):
            prompts.append(messages[0].content[0].text)
            async for event in original(system_prompt, messages, tools, **kw):
                yield event

        provider.stream = _capturing
        await compact_messages(
            [_user("read part 1"), _assistant("part 1 says: apple")],
            previous_summary, None, provider, "m", _to_llm,
        )
        prompt = prompts[0]
        assert "## Collected Results" in prompt
        assert "verbatim" in prompt
        results_at = prompt.index("## Collected Results")
        assert prompt.index("## Progress") < results_at < prompt.index("## Next Steps")
        if previous_summary:
            assert "never drop a collected result" in prompt

    @pytest.mark.asyncio
    async def test_the_summary_call_asks_for_no_cache_breakpoints(self):
        provider = _SummaryProvider("summary")
        await compact_messages([_user("hi")], None, None, provider, "m", _to_llm)
        assert provider.kwargs == [{"prompt_caching": False}]

    @pytest.mark.asyncio
    async def test_the_summary_call_carries_the_given_output_cap(self):
        provider = _SummaryProvider("summary")
        await compact_messages(
            [_user("hi")], None, None, provider, "m", _to_llm, max_tokens=32000
        )
        assert provider.max_tokens == [32000]

    @pytest.mark.asyncio
    async def test_a_stream_error_is_not_ok_and_keeps_its_usage(self):
        from istota.llm.provider import StreamError

        class _RefusingProvider:
            async def stream(self, *a, **k):
                yield StreamError(
                    message=AssistantMessage(
                        stop_reason="error",
                        error_message="HTTP 400: nope",
                        usage=Usage(input_tokens=300),
                    )
                )

        outcome = await compact_messages(
            [_user("hi")], "earlier summary", None, _RefusingProvider(), "m", _to_llm
        )
        assert outcome.ok is False
        assert outcome.error == "HTTP 400: nope"
        assert outcome.summary == "earlier summary"
        assert outcome.usage.input_tokens == 300

    @pytest.mark.asyncio
    async def test_an_empty_summary_is_a_failure(self):
        outcome = await compact_messages(
            [_user("hi")], None, None, _SummaryProvider("  \n"), "m", _to_llm
        )
        assert outcome.ok is False
        assert "empty" in outcome.error

    @pytest.mark.asyncio
    async def test_a_summary_cut_at_the_output_cap_is_a_failure(self):
        provider = _SummaryProvider(
            "## Goal\nCollect words\n\n## Collected Results\n- part_01: amber",
            usage=Usage(output_tokens=16384),
            stop_reason="max_tokens",
        )
        outcome = await compact_messages(
            [_user("hi")], "earlier summary", None, provider, "m", _to_llm
        )
        assert outcome.ok is False
        assert "output token cap" in outcome.error
        assert outcome.summary == "earlier summary"
        assert outcome.usage.output_tokens == 16384

    @pytest.mark.asyncio
    async def test_tracks_file_operations_across_cycles(self):
        provider = _SummaryProvider("summary")
        msgs = [
            AssistantMessage(
                content=[
                    ToolCallContent(id="r", name="Read", arguments={"file_path": "/a.py"}),
                    ToolCallContent(id="w", name="Write", arguments={"file_path": "/b.py"}),
                ],
                stop_reason="tool_use",
            ),
        ]
        prev = CompactionDetails(read_files=["/old.py"], modified_files=[])
        details = (
            await compact_messages(msgs, "prev summary", prev, provider, "m", _to_llm)
        ).details
        assert "/a.py" in details.read_files
        assert "/old.py" in details.read_files  # carried forward
        assert "/b.py" in details.modified_files

    @pytest.mark.asyncio
    async def test_a_path_that_is_not_a_string_is_left_out(self):
        # ISSUE-1163: arguments are recorded as the model sent them.
        msgs = [
            AssistantMessage(
                content=[
                    ToolCallContent(id="r", name="Read", arguments={"file_path": ["/a.py"]}),
                    ToolCallContent(id="w", name="Write", arguments={"file_path": "/b.py"}),
                ],
                stop_reason="tool_use",
            ),
        ]
        outcome = await compact_messages(msgs, None, None, _SummaryProvider("s"), "m", _to_llm)
        assert outcome.ok
        assert outcome.details.read_files == []
        assert outcome.details.modified_files == ["/b.py"]

    @pytest.mark.asyncio
    async def test_failure_returns_previous_summary_and_is_not_ok(self):
        class _BoomProvider:
            async def stream(self, *a, **k):
                raise RuntimeError("network down")
                yield  # pragma: no cover

        outcome = await compact_messages(
            [_user("hi")], "earlier summary", None, _BoomProvider(), "m", _to_llm
        )
        assert outcome.ok is False
        assert outcome.error == "network down"
        assert outcome.summary == "earlier summary"

    @pytest.mark.asyncio
    async def test_input_truncated_to_max_chars(self):
        # NB-10: the serialized conversation fed to the summarizer is bounded so
        # the summary request can't itself overflow.
        from istota.llm.provider import StreamDone

        class _RecordingProvider:
            def __init__(self):
                self.prompt = ""

            async def stream(self, system_prompt, messages, tools, *, model="", max_tokens=16384, **kw):
                self.prompt = messages[-1].content[0].text
                yield StreamDone(message=AssistantMessage(content=[TextContent(text="S")]))

        provider = _RecordingProvider()
        # Ten big messages → a large serialized transcript.
        msgs = [_user("Q" * 20000) for _ in range(10)]
        await compact_messages(
            msgs, None, None, provider, "m", _to_llm, max_input_chars=10000
        )
        assert "elided to fit" in provider.prompt
        # The elided conversation section is bounded (plus fixed scaffolding).
        assert len(provider.prompt) < 30000

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("previous_chars", "conversation_chars"),
        [
            pytest.param(12_000, 28_000, id="spends-the-same-budget"),
            pytest.param(60_000, 10_000, id="new-turns-keep-a-quarter"),
        ],
    )
    async def test_the_previous_summary_counts_toward_the_input_budget(
        self, previous_chars, conversation_chars
    ):
        from ._mock_provider import MockProvider

        provider = MockProvider([AssistantMessage(content=[TextContent(text="S")])])
        await compact_messages(
            [_user("Q" * 200_000)],
            "Z" * previous_chars,
            None,
            provider,
            "m",
            _to_llm,
            max_input_chars=40_000,
        )
        prompt = provider.calls[0]["messages"][-1].content[0].text
        assert prompt.count("Z") == previous_chars
        # The serializer's label takes a few characters of the kept head.
        assert conversation_chars - 100 < prompt.count("Q") <= conversation_chars


class TestImageLossNotice:
    """An ``ImageContent`` block matched neither serializer branch, so the
    summarizer never learned an image had been in the conversation — and the
    model carried on a multi-turn task believing it could still see one. The
    notice is the floor; the pin below is what keeps the capability."""

    @pytest.mark.asyncio
    async def test_the_summary_prompt_names_each_lost_image(self):
        from istota.llm.provider import StreamDone

        class _RecordingProvider:
            def __init__(self):
                self.prompt = ""

            async def stream(self, system_prompt, messages, tools, *, model="", max_tokens=16384, **kw):
                self.prompt = messages[-1].content[0].text
                yield StreamDone(message=AssistantMessage(content=[TextContent(text="S")]))

        provider = _RecordingProvider()
        msgs = [
            UserMessage(
                content=[
                    TextContent(text="what is in these?"),
                    ImageContent(media_type="image/png", data="AAAA", display_name="shot.png"),
                    ImageContent(media_type="image/jpeg", data="BBBB", display_name="photo.jpg"),
                ]
            ),
            _assistant("a screenshot and a photo"),
        ]
        await compact_messages(msgs, None, None, provider, "m", _to_llm)

        assert "[image shot.png — no longer in context]" in provider.prompt
        assert "[image photo.jpg — no longer in context]" in provider.prompt
        # The base64 payload is never part of a summary prompt.
        assert "AAAA" not in provider.prompt

    def test_a_tool_result_image_is_named_too(self):

        text = _serialize_for_summary(
            [
                ToolResultMessage(
                    tool_call_id="c1",
                    tool_name="screenshot",
                    content=[
                        TextContent(text="captured"),
                        ImageContent(media_type="image/png", data="CCCC"),
                    ],
                )
            ]
        )
        assert "captured" in text
        assert "no longer in context" in text
        assert "CCCC" not in text


class TestTheSummaryInputIsShapedPerMessage:
    def test_one_giant_tool_result_is_capped_head_and_tail(self):
        from istota.session.compaction import _SUMMARY_TOOL_RESULT_CHARS

        big = "HEAD" + "x" * 50_000 + "TAIL"
        text = _serialize_for_summary(
            [
                _user("find it"),
                ToolResultMessage(
                    tool_call_id="c1", tool_name="Bash", content=[TextContent(text=big)]
                ),
                _assistant("found it"),
            ]
        )
        assert "HEAD" in text and "TAIL" in text
        assert f"[{len(big) - _SUMMARY_TOOL_RESULT_CHARS} chars of tool output elided]" in text
        assert len(text) < _SUMMARY_TOOL_RESULT_CHARS + 500
        # The turns around it are untouched.
        assert "find it" in text and "found it" in text

    def test_a_short_tool_result_is_left_whole(self):
        text = _serialize_for_summary(
            [
                ToolResultMessage(
                    tool_call_id="c1", tool_name="Read", content=[TextContent(text="small")]
                )
            ]
        )
        assert text == "[tool_result Read]\nsmall"

    @pytest.mark.asyncio
    async def test_a_value_mid_tool_result_reaches_the_summarizer_when_it_fits(self):
        # ISSUE-846: the eval's word sat mid-file, and the per-result cap cut it
        # out even though the whole input was far inside the summary budget.
        provider = _SummaryProvider("summary")
        prompts: list[str] = []
        original = provider.stream

        async def _capturing(system_prompt, messages, tools, **kw):
            prompts.append(messages[0].content[0].text)
            async for event in original(system_prompt, messages, tools, **kw):
                yield event

        provider.stream = _capturing
        filler = "filler line\n" * 400
        part = f"{filler}fragment: garnet\n{filler}"
        msgs = [
            _user("collect the word from each part"),
            ToolResultMessage(
                tool_call_id="c1", tool_name="Read", content=[TextContent(text=part)]
            ),
        ]
        await compact_messages(
            msgs, None, None, provider, "m", _to_llm, max_input_chars=98_304
        )
        assert "fragment: garnet" in prompts[0]
        assert "chars of tool output elided" not in prompts[0]

    @pytest.mark.asyncio
    async def test_results_are_capped_once_the_input_exceeds_the_budget(self):
        provider = _SummaryProvider("summary")
        prompts: list[str] = []
        original = provider.stream

        async def _capturing(system_prompt, messages, tools, **kw):
            prompts.append(messages[0].content[0].text)
            async for event in original(system_prompt, messages, tools, **kw):
                yield event

        provider.stream = _capturing
        big = "HEAD" + "x" * 50_000 + "TAIL"
        msgs = [
            _user("find it"),
            ToolResultMessage(
                tool_call_id="c1", tool_name="Bash", content=[TextContent(text=big)]
            ),
            _assistant("found it"),
        ]
        await compact_messages(
            msgs, None, None, provider, "m", _to_llm, max_input_chars=20_000
        )
        assert "chars of tool output elided" in prompts[0]
        assert "summarization window" not in prompts[0]
        assert "find it" in prompts[0] and "found it" in prompts[0]

    @pytest.mark.asyncio
    async def test_reasoning_never_reaches_the_summary_prompt(self):
        # Through the native brain's real conversion, so the test does not rest
        # on whether `_convert_to_llm` happens to drop thinking blocks.
        from istota.brain.native import NativeBrain
        from istota.config import NativeBrainConfig
        from istota.llm.types import ThinkingContent

        prompts: list[str] = []

        class _RecordingProvider:
            async def stream(self, system_prompt, messages, tools, **kw):
                from istota.llm.provider import StreamDone

                prompts.append(messages[-1].content[0].text)
                yield StreamDone(message=AssistantMessage(content=[TextContent(text="S")]))

        brain = NativeBrain(NativeBrainConfig(model="m"), provider=_RecordingProvider())
        msgs = [
            _user("question"),
            AssistantMessage(
                content=[
                    ThinkingContent(thinking="SECRET-REASONING-77"),
                    TextContent(text="the visible answer"),
                ],
                stop_reason="end_turn",
            ),
        ]
        outcome = await compact_messages(
            msgs, None, None, _RecordingProvider(), "m", brain._convert_to_llm
        )
        assert outcome.ok is True
        assert "the visible answer" in prompts[0]
        assert "SECRET-REASONING-77" not in prompts[0]


class TestFindImageMessage:
    def test_returns_the_first_image_bearing_user_message(self):
        img = UserMessage(
            content=[
                TextContent(text="look"),
                ImageContent(media_type="image/png", data="AAAA", display_name="a.png"),
            ]
        )
        assert find_image_message([_user("hi"), img, _assistant("ok")]) is img

    def test_none_when_no_message_carries_an_image(self):
        assert find_image_message([_user("hi"), _assistant("ok")]) is None

    def test_a_tool_result_image_is_not_pinned(self):
        # A ``ToolResultMessage`` must follow its ``tool_call``. Hoisting one to
        # the head of the compacted list would strand it and 400 the request.
        result = ToolResultMessage(
            tool_call_id="c1",
            tool_name="screenshot",
            content=[ImageContent(media_type="image/png", data="AAAA")],
        )
        assert find_image_message([result]) is None


class TestPlanImagePin:
    def _prefix(self, *, images=1):
        return [
            UserMessage(
                content=[
                    TextContent(text="PROMPT-MARKER"),
                    *[
                        ImageContent(
                            media_type="image/png",
                            data="AAAA",
                            display_name=f"shot{i}.png",
                        )
                        for i in range(images)
                    ],
                ]
            ),
            _assistant("working"),
        ]

    def test_the_pin_holds_the_blocks_and_a_label_not_the_prompt(self):
        pin, _summary_input = plan_image_pin(self._prefix())
        assert isinstance(pin, UserMessage)
        assert isinstance(pin.content[0], TextContent)
        assert "PROMPT-MARKER" not in pin.content[0].text
        assert [c.display_name for c in pin.content[1:]] == ["shot0.png"]

    def test_the_summary_input_keeps_the_text_and_drops_the_pinned_blocks(self):
        prefix = self._prefix()
        _pin, summary_input = plan_image_pin(prefix)
        rendered = _serialize_for_summary(summary_input)
        assert "PROMPT-MARKER" in rendered
        assert "no longer in context" not in rendered
        # And the caller's own list is untouched.
        assert any(isinstance(c, ImageContent) for c in prefix[0].content)

    def test_a_tool_result_image_still_reads_as_lost(self):
        # It is never pinned, so the notice about it is true.
        prefix = [
            *self._prefix(),
            ToolResultMessage(
                tool_call_id="c1",
                tool_name="screenshot",
                content=[ImageContent(media_type="image/png", data="BBBB")],
            ),
        ]
        _pin, summary_input = plan_image_pin(prefix)
        assert "no longer in context" in _serialize_for_summary(summary_input)

    def test_nothing_to_pin_returns_the_prefix_unchanged(self):
        prefix = [_user("hi"), _assistant("ok")]
        pin, summary_input = plan_image_pin(prefix)
        assert pin is None
        assert summary_input is prefix

    def test_a_pin_too_large_for_the_recent_budget_is_refused(self):
        # `find_cut_point` returns 0 when the walk back does not reach
        # `keep_recent_tokens` before index 0, so a pin that swallows that
        # budget on its own turns compaction into a permanent no-op and the
        # request goes out over-window.
        pin, summary_input = plan_image_pin(self._prefix(images=20), 4)
        assert pin is None
        assert "no longer in context" in _serialize_for_summary(summary_input)

    def test_a_zero_budget_asks_for_no_size_check(self):
        pin, _ = plan_image_pin(self._prefix(images=20), 0)
        assert pin is not None


# --------------------------------------------------------------------------- #
# ISSUE-375: the standing instructions survive a real proactive cut
# --------------------------------------------------------------------------- #

SYSTEM_SENTINEL = "ISTOTA-SYSTEM-SENTINEL-9c41f2"
REQUEST_SENTINEL = "USER-REQUEST-SENTINEL-4ab7e0"


def _tripping_usage() -> Usage:
    """What a turn reports to trip the threshold in `_run_compacting_task`.

    The size is on the output side. A request's input is the fixed prefix plus
    the messages it carried, so a large input over a tiny prompt reads as a
    prefix no cut can free, and the cut is refused (ISSUE-1321).
    """
    return Usage(input_tokens=20, output_tokens=10_000)


def _bulky_tool_turn() -> AssistantMessage:
    """A turn that both continues the loop and trips the cut.

    The tool call is what makes the loop run ``prepare_next_turn`` at all; the
    reported usage is what trips ``should_compact`` against the window; and
    the bulky narration is what makes the walk back from the newest reach the
    recent budget before index 0, so the cut lands *after* the initial user
    message rather than returning 0.
    """
    return AssistantMessage(
        content=[
            TextContent(text="z" * 20_000),
            ToolCallContent(
                id="c1",
                name="Write",
                arguments={"file_path": "out.txt", "content": "hi"},
            ),
        ],
        usage=_tripping_usage(),
        stop_reason="tool_use",
    )


def _summary_turn() -> AssistantMessage:
    # The compaction summary call draws from the same script. Its text names
    # neither sentinel, which is what lets the post-cut assertions below read an
    # absence as "the initial user message is gone" rather than as "the
    # summarizer happened not to quote it".
    return AssistantMessage(
        content=[TextContent(text="## Goal\nwrite a file")], stop_reason="end_turn"
    )


def _final_turn() -> AssistantMessage:
    # The small non-zero usage is load-bearing. `estimate_context_tokens` walks
    # back to the newest message reporting `total_tokens > 0`, so with 25 here
    # the check after this terminal turn is under the threshold and no second
    # compaction fires. Drop it and the walk falls through to the bulky turn's
    # 10,020, a second cut fires, the script runs out of turns, and the run fails
    # somewhere far from the line that caused it.
    return AssistantMessage(
        content=[TextContent(text="done")],
        usage=Usage(input_tokens=20, output_tokens=5),
        stop_reason="end_turn",
    )


class _FakeToolServer:
    """Answers the scripted `Write` call without a real tool server.

    The tool call exists only to make the loop take a second turn, so nothing
    here asserts anything was written. Faking it keeps an out-of-process
    dependency out of a test whose subject is compaction: `_start_tool_server`
    otherwise spawns `python -m istota.sandbox.tool_server` with `env={}` (the request
    carries none), which works only while the project is installed into the
    running interpreter — and when it does not, the failure surfaces as
    "expected exactly one compaction, got 0" rather than as "the tool server
    did not start". Same fake shape `tests/native/test_native_brain.py` uses.
    """

    failure = None
    tools: list[str] = []

    async def aclose(self):
        return None

    async def call(self, name, call_id, args, on_update, abort):
        from istota.agent.tools import ToolResult

        return ToolResult(content=[TextContent(text="ok")])


@pytest.fixture
def _no_tool_server(monkeypatch):
    async def _fake_start(self, req, abort):
        return _FakeToolServer()

    from istota.brain.native import NativeBrain

    monkeypatch.setattr(NativeBrain, "_start_tool_server", _fake_start)


def _read_session_log(root) -> list[dict]:
    files = sorted((root / "alice").glob("*.jsonl"))
    assert files, f"no session log was written under {root / 'alice'}"
    assert len(files) == 1, f"expected one session log, found {files}"
    return [
        json.loads(line)
        for line in files[0].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _composed_file(tmp_path):
    # The sentinel leads the file, so the session-log assertion below cannot
    # start passing or failing on `max_content_chars` head-and-tail truncation —
    # a policy value these tests never name. The `truncated` assertion is the
    # second half of that.
    path = tmp_path / "task_4471_system_prompt.txt"
    path.write_text(
        f"{SYSTEM_SENTINEL}\nYou are Istota, a helpful assistant bot.\n"
        "## Important rules\n1. Only access resources that belong to alice.\n",
        encoding="utf-8",
    )
    return path


def _run_compacting_task(
    tmp_path, *, composed, prompt, turns=None, reasoning_bound_to_prefix=None, **config
):
    """One `NativeBrain.execute` whose window forces a cut mid-run.

    Module-level rather than a method, so the negative control below calls the
    same function as the positive class instead of instantiating it. A control
    that reaches its subject through another test class's `self` silently stops
    running whatever setup that class grows later — and a control that has
    quietly stopped being able to fail is the one thing worse than no control.

    ``reasoning_bound_to_prefix`` set puts that property on the provider, as
    the Messages provider (true) and the compat provider (false) carry it.
    ``config`` overrides the `NativeBrainConfig` fields set below.
    """
    from istota.brain import BrainRequest
    from istota.brain.native import NativeBrain
    from istota.config import NativeBrainConfig, SessionLogConfig

    from ._mock_provider import MockProvider

    root = tmp_path / "logs"
    provider = MockProvider(
        list(turns) if turns is not None
        else [_bulky_tool_turn(), _summary_turn(), _final_turn()]
    )
    if reasoning_bound_to_prefix is not None:
        provider.reasoning_bound_to_prefix = reasoning_bound_to_prefix
    fields = dict(
        model="claude-sonnet-4-6",
        # A window small enough that the first turn's reported usage trips
        # `should_compact` (threshold 9000), and a recent budget the bulky
        # turn clears on its own. 20,000 chars is chosen against the 3000 here
        # through the chars/4 estimate: below roughly 12,000 `find_cut_point`
        # returns 0 and nothing is compacted, which fails loudly at
        # `_assert_one_compaction` rather than passing quietly. The window
        # also has to hold that kept turn and a summary below the threshold,
        # or the cut is refused (ISSUE-1321).
        context_window=12_000,
        compaction_keep_recent_tokens=3000,
        session_log=SessionLogConfig(enabled=True, dir=str(root)),
    )
    fields.update(config)
    brain = NativeBrain(NativeBrainConfig(**fields), provider=provider)
    req = BrainRequest(
        prompt=prompt,
        allowed_tools=["Write"],
        cwd=tmp_path,
        env={},
        timeout_seconds=30,
        model="claude-sonnet-4-6",
        task_id=4471,
        attempt=1,
        user_id="alice",
        source_type="talk",
        conversation_token="a1b2c3d4",
        composed_system_prompt_path=composed,
    )
    result = brain.execute(req)
    return result, provider, _read_session_log(root)


def _split_calls(provider, expected=3):
    """The provider calls, split into main-model and compaction-summary.

    The summary call is the one compaction makes: no system prompt and no
    tools. Splitting on that rather than on an index means a further call
    appearing later fails a count assertion instead of silently shifting which
    call is being asserted about.
    """
    assert len(provider.calls) == expected, provider.calls
    main = [c for c in provider.calls if c["tools"]]
    summary = [c for c in provider.calls if not c["tools"]]
    assert len(summary) == 1, "expected exactly one compaction summary call"
    assert summary[0]["system_prompt"] == ""
    return main, summary[0]


def _assert_one_compaction(records, trigger):
    cuts = [r for r in records if r["type"] == "compaction"]
    assert len(cuts) == 1, f"expected exactly one compaction, got {len(cuts)}"
    assert cuts[0]["trigger"] == trigger
    return cuts[0]




@pytest.mark.usefixtures("_no_tool_server")
class TestTheSystemHalfSurvivesACut:
    """ISSUE-375, end to end, against cuts that really happen.

    ``executor.build_prompt()`` used to return one string holding Istota's
    identity, emissaries, persona, tool descriptions, skill inventory, rules and
    the user's request, and ``NativeBrain`` put that string at index 0 of
    ``ctx.messages``. ``find_cut_point`` walks back from the newest, so index 0
    is the first thing any compaction drops — and the model then ran on for the
    rest of a long task with a model-written summary where its standing
    instructions had been.

    A unit test over ``_system_prompt_parts`` proves the file is read. It cannot
    prove this, because the fault was never in the reading: it was in *where the
    text lives*, and only a real cut moves that boundary.

    Both cut paths are covered, and the second is not redundant. The proactive
    path returns a message list and never sees the system prompt at all, while
    the reactive overflow path *rebuilds the whole ``AgentContext``* — so there
    the system half survives because ``_build_recovery_context`` is handed it
    and passes it on, which is a line of code that can be deleted rather than a
    structural impossibility. A test pinned to ``trigger == "proactive"`` alone
    would stay green through exactly that deletion.

    ``TestThePreSplitShapeLosesIt`` below is the control: the same run with the
    same text carried on ``req.prompt`` instead, which is the shape ISSUE-375
    describes, and it loses the sentinel at the same cut.
    """

    def _proactive(self, tmp_path):
        return _run_compacting_task(
            tmp_path, composed=_composed_file(tmp_path), prompt=REQUEST_SENTINEL
        )

    def _assert_the_cut_dropped_index_zero(self, records):
        cut = _assert_one_compaction(records, "proactive")
        # The cut really dropped the initial user message, which is the whole
        # premise: index 0 gone, the assistant turn and its result kept.
        assert cut["cut_index"] == 1
        assert cut["messages_dropped"] == 1
        return cut

    def test_the_system_sentinel_is_supplied_again_after_the_cut(self, tmp_path):
        result, provider, records = self._proactive(tmp_path)
        assert result.success is True
        (first, after), _summary = _split_calls(provider)
        self._assert_the_cut_dropped_index_zero(records)

        assert SYSTEM_SENTINEL in first["system_prompt"]
        assert SYSTEM_SENTINEL in after["system_prompt"]
        # Verbatim, not merely present: the fix is that compaction never reaches
        # `AgentContext.system_prompt` at all, so the two are the same bytes.
        assert after["system_prompt"] == first["system_prompt"]

    def test_the_system_sentinel_never_enters_the_compactable_history(self, tmp_path):
        _result, provider, records = self._proactive(tmp_path)
        (first, after), summary = _split_calls(provider)
        cut = self._assert_the_cut_dropped_index_zero(records)

        # Asserted as a pairing. Every line below is an absence, and an absence
        # alone is vacuous here: with the composed part removed from
        # `_system_prompt_parts` the file is never read at all, so they all hold
        # for the wrong reason and this test stays green through the exact
        # regression it names. Measured — that removal leaves every absence
        # passing and only this line red.
        assert SYSTEM_SENTINEL in first["system_prompt"]
        # Not in the initial user message …
        assert SYSTEM_SENTINEL not in str(first["messages"])
        # … so it cannot be in what the summarizer was handed. This is the
        # falsifiable half of "absent from the summary input": it is built from
        # the real `ctx.messages` the cut handed over.
        assert SYSTEM_SENTINEL not in str(summary["messages"])
        # … nor in the `CompactionSummaryMessage` the next turn carries, which
        # is what would go red if anything post-cut re-injected system text into
        # `messages`.
        assert SYSTEM_SENTINEL not in str(after["messages"])
        # The positive control for the three lines above: the string being
        # searched is really the rebuilt message list, not an empty repr.
        assert "[Summary of earlier conversation]" in str(after["messages"])
        # And the summary text itself. A tautology under the scripted
        # summarizer — the text comes from `_summary_turn`, so no production
        # change can put the sentinel in it — kept because the property is what
        # the spec names and the line above is what enforces it.
        assert SYSTEM_SENTINEL not in cut["summary"]

    def test_the_proactive_summary_call_carries_the_attempts_cap(self, tmp_path):
        _result, provider, _records = self._proactive(tmp_path)
        main, summary = _split_calls(provider)
        assert [c["max_tokens"] for c in main] == [3000, 3000]
        assert summary["max_tokens"] == 3000

    def test_the_blocking_threshold_leaves_room_for_the_cap(self, tmp_path):
        # A 100k window sends a cap of 25,000, so 80,000 tokens in, the next
        # request would not fit; the old 16,384 reserve let it go out uncut.
        first = _bulky_tool_turn()
        first.usage = Usage(input_tokens=20, output_tokens=80_000)
        _result, provider, records = _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            turns=[first, _summary_turn(), _final_turn()],
            context_window=100_000,
        )
        _assert_one_compaction(records, "proactive")
        _main, summary = _split_calls(provider)
        assert summary["max_tokens"] == 25_000

    def test_an_explicit_reserve_below_the_cap_is_kept(self, tmp_path):
        first = _bulky_tool_turn()
        first.usage = Usage(input_tokens=20, output_tokens=80_000)
        result, provider, records = _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            turns=[first, _final_turn()],
            context_window=100_000,
            compaction_reserve_tokens=10_000,
        )
        assert result.success, result.result_text
        assert [c["max_tokens"] for c in provider.calls] == [25_000, 25_000]
        assert not [r for r in records if r["type"] == "compaction"]

    def test_the_request_sentinel_is_the_half_the_cut_reclaims(self, tmp_path):
        """The user half behaves as before: present on turn one, summarized away.

        This is also what stops the assertions above being vacuous. A run whose
        compaction never fired would show the system sentinel on both turns too
        — because nothing was cut. The request sentinel leaving is the evidence
        that the cut this test forces actually happened.
        """
        _result, provider, records = self._proactive(tmp_path)
        (first, after), summary = _split_calls(provider)
        self._assert_the_cut_dropped_index_zero(records)

        assert REQUEST_SENTINEL in str(first["messages"])
        assert REQUEST_SENTINEL not in first["system_prompt"]
        # The summarizer saw it — carrying it forward in reduced form is what
        # the summary is for.
        assert REQUEST_SENTINEL in str(summary["messages"])
        # And the scripted summary does not repeat it, so its absence here is
        # the cut rather than the summarizer's wording.
        assert REQUEST_SENTINEL not in str(after["messages"])

    def test_the_system_sentinel_also_survives_the_overflow_recovery_cut(
        self, tmp_path
    ):
        """The reactive path rebuilds the context, so it can lose the prompt.

        `_build_recovery_context` constructs a fresh `AgentContext` rather than
        returning a message list, and the system half survives only because it
        is passed in and passed on. That is a deletable argument, not a
        structural guarantee, so it gets its own cut rather than riding on the
        proactive one.
        """
        overflow = AssistantMessage(
            stop_reason="error", error_message="API Error: 400 context length exceeded"
        )
        _result, provider, records = _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            # First turn overflows before any tool runs, so recovery force-
            # compacts the transcript and continues from the summary.
            turns=[overflow, _summary_turn(), _final_turn()],
        )
        main, _summary = _split_calls(provider)
        _assert_one_compaction(records, "overflow")

        # Every main-model call, the one after the recovery included, still
        # carries the standing instructions.
        assert len(main) == 2, "expected the overflowing turn and the continue"
        for call in main:
            assert SYSTEM_SENTINEL in call["system_prompt"]
        assert SYSTEM_SENTINEL not in str(main[-1]["messages"])

    def test_the_overflow_recovery_summary_adds_its_spend_but_not_a_turn(
        self, tmp_path
    ):
        overflow = AssistantMessage(
            stop_reason="error", error_message="API Error: 400 context length exceeded"
        )
        summary = AssistantMessage(
            content=[TextContent(text="## Goal\nwrite a file")],
            usage=Usage(input_tokens=700, output_tokens=40),
            stop_reason="end_turn",
        )
        result, _provider, records = _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            turns=[overflow, summary, _final_turn()],
        )
        _assert_one_compaction(records, "overflow")
        assert result.usage.output_tokens == 5 + 40
        # The overflowed request reported no usage, so the final turn is the
        # only one in the task usage; the summary adds none (ISSUE-845).
        assert result.usage.turns == 1

    def test_the_session_log_records_one_context_across_a_compacting_run(
        self, tmp_path
    ):
        _result, _provider, records = self._proactive(tmp_path)
        self._assert_the_cut_dropped_index_zero(records)

        contexts = [r for r in records if r["type"] == "context"]
        # Written once, before the loop starts. A compaction rebuilding the
        # context must not produce a second one, which is the property this run
        # can plausibly break and a non-compacting run cannot test.
        assert len(contexts) == 1
        context = contexts[0]
        assert SYSTEM_SENTINEL in context["system_prompt"]
        assert context["system_prompt_source"] == "builtin+composed"
        # `truncated` is written at the record's top level and only when true,
        # so this reads as "the composed prompt fit `max_content_chars`". The
        # sentinel leads the file as well, so nothing here rests on that value.
        assert "truncated" not in context


@pytest.mark.usefixtures("_no_tool_server")
class TestThePreSplitShapeLosesIt:
    """The control for the class above, and the shape ISSUE-375 reports.

    Same window, same script, same cut — but the standing instructions ride on
    ``req.prompt`` the way they did before the split, so they are the text at
    index 0 of ``ctx.messages`` and the cut takes them. Without this, every
    assertion above could be read as "compaction did nothing", and a test
    asserting against an artifact has to be shown able to fail.
    """

    def test_instructions_on_the_user_turn_do_not_survive_the_cut(self, tmp_path):
        _result, provider, records = _run_compacting_task(
            tmp_path,
            composed=None,
            prompt=f"{SYSTEM_SENTINEL}\nYou are Istota.\n\n{REQUEST_SENTINEL}",
        )
        (first, after), _summary = _split_calls(provider)
        _assert_one_compaction(records, "proactive")

        # It was there on turn one, in the message compaction is allowed to eat.
        assert SYSTEM_SENTINEL in str(first["messages"])
        assert SYSTEM_SENTINEL not in first["system_prompt"]
        # And after one cut the model runs on without it. That is the defect.
        assert SYSTEM_SENTINEL not in str(after["messages"])
        assert SYSTEM_SENTINEL not in after["system_prompt"]


# --------------------------------------------------------------------------- #
# A failed proactive summary never cuts
# --------------------------------------------------------------------------- #


def _bulky_turn(n: int) -> AssistantMessage:
    """`_bulky_tool_turn`, with a distinct call per turn.

    A run that compacts more than once repeats this turn, and identical calls
    would feed loop detection rather than the compaction under test.
    """
    return AssistantMessage(
        content=[
            TextContent(text="z" * 20_000),
            ToolCallContent(
                id=f"c{n}",
                name="Write",
                arguments={"file_path": f"out{n}.txt", "content": "hi"},
            ),
        ],
        usage=_tripping_usage(),
        stop_reason="tool_use",
    )


def _failed_summary_turn() -> AssistantMessage:
    # A permanent status, so the retrying provider hands it straight back
    # rather than spending the backoff on it.
    return AssistantMessage(
        stop_reason="error", error_message="HTTP 400: summary request refused"
    )


@pytest.mark.usefixtures("_no_tool_server")
class TestAFailedProactiveSummaryNeverCuts:
    """The proactive path used to cut on a failed summary.

    `compact_messages` handed back the previous summary (or `""`) on failure,
    and `prepare_next_turn` replaced `ctx.messages[:cut]` with it all the same,
    so the model lost the dropped turns and was never told. The overflow path
    already refused to continue on an empty summary; this one did not.
    """

    def test_the_next_request_still_carries_the_uncut_context(self, tmp_path):
        result, provider, records = _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            turns=[_bulky_turn(1), _failed_summary_turn(), _final_turn()],
        )
        assert result.success is True
        (_first, after), _summary = _split_calls(provider)

        # The initial request is still there, verbatim, and no summary stands
        # in for it.
        assert REQUEST_SENTINEL in str(after["messages"])
        assert not any(
            isinstance(m, CompactionSummaryMessage) for m in after["messages"]
        )
        cut = _assert_one_compaction(records, "proactive")
        assert cut["ok"] is False
        assert "summary request refused" in cut["error"]
        assert cut["messages_dropped"] == 0

    def test_two_failures_turn_proactive_compaction_off(self, tmp_path):
        # Each bulky turn trips the threshold. The first two boundaries try a
        # summary and fail; the third must not try at all. Had it tried, it
        # would take the final turn as its summary and the run would then
        # exhaust the script.
        turns = [
            _bulky_turn(1), _failed_summary_turn(),
            _bulky_turn(2), _failed_summary_turn(),
            _bulky_turn(3),
            _final_turn(),
        ]
        result, provider, records = _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            turns=turns,
        )
        assert result.success is True, result.result_text
        assert len(provider.calls) == 6
        summaries = [c for c in provider.calls if not c["tools"]]
        assert len(summaries) == 2
        cuts = [r for r in records if r["type"] == "compaction"]
        assert [c["ok"] for c in cuts] == [False, False]

    def test_a_retry_after_one_failure_still_cuts(self, tmp_path):
        result, provider, records = _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            turns=[
                _bulky_turn(1), _failed_summary_turn(),
                _bulky_turn(2), _summary_turn(),
                _final_turn(),
            ],
        )
        assert result.success is True, result.result_text
        cuts = [r for r in records if r["type"] == "compaction"]
        assert [c["ok"] for c in cuts] == [False, True]
        assert REQUEST_SENTINEL not in str(provider.calls[-1]["messages"])

    def test_the_summary_call_adds_its_spend_but_not_a_turn(self, tmp_path):
        # A compaction is part of the turn it happened in (ISSUE-845), so the
        # persisted `turns` agrees with the session log's loop-turn count.
        summary = AssistantMessage(
            content=[TextContent(text="## Goal\nwrite a file")],
            usage=Usage(input_tokens=700, output_tokens=40),
            stop_reason="end_turn",
        )
        result, _provider, records = _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            turns=[_bulky_tool_turn(), summary, _final_turn()],
        )
        # Two main turns (10,020 and 25 tokens) plus the summary's 740.
        assert result.usage.output_tokens == 10_000 + 5 + 40
        assert result.usage.billed_input_tokens == 20 + 20 + 700
        assert result.usage.turns == 2
        (final,) = [r for r in records if r["type"] == "result"]
        assert final["turns"] == result.usage.turns
        cut = _assert_one_compaction(records, "proactive")
        assert cut["ok"] is True
        assert cut["usage"]["input_tokens"] == 700
        assert cut["usage"]["output_tokens"] == 40


# --------------------------------------------------------------------------- #
# Thinking across compaction
# --------------------------------------------------------------------------- #


def _signed_thinking(signature: str = "sig-before-the-cut") -> ThinkingContent:
    return ThinkingContent(
        thinking="",
        details=[{"type": "thinking", "thinking": "", "signature": signature}],
        source_field=ANTHROPIC_THINKING_SOURCE,
    )


def _thinking_tool_turn(n: int = 1, usage: Usage | None = None) -> AssistantMessage:
    """`_bulky_turn` with a signed thinking block ahead of its text."""
    return AssistantMessage(
        content=[
            _signed_thinking(f"sig-{n}"),
            TextContent(text="z" * 20_000),
            ToolCallContent(
                id=f"c{n}",
                name="Write",
                arguments={"file_path": f"out{n}.txt", "content": "hi"},
            ),
        ],
        usage=usage or _tripping_usage(),
        stop_reason="tool_use",
    )


def _thinking_blocks(messages) -> list[ThinkingContent]:
    return [
        block
        for m in messages
        if isinstance(m, AssistantMessage)
        for block in m.content
        if isinstance(block, ThinkingContent)
    ]


def _kept_tool_calls(messages) -> list[str]:
    return [
        block.id
        for m in messages
        if isinstance(m, AssistantMessage)
        for block in m.content
        if isinstance(block, ToolCallContent)
    ]


class TestStripReasoning:
    def test_every_thinking_block_goes_and_the_rest_keep_their_order(self):
        call = ToolCallContent(id="c1", name="Write", arguments={})
        msgs = [
            _user("q"),
            AssistantMessage(
                content=[_signed_thinking("a"), TextContent(text="t"), _signed_thinking("b"), call],
                stop_reason="tool_use",
            ),
            ToolResultMessage(tool_call_id="c1", content=[TextContent(text="ok")]),
        ]
        out = strip_reasoning(msgs)
        assert _thinking_blocks(out) == []
        assert [type(b) for b in out[1].content] == [TextContent, ToolCallContent]
        assert out[1].content[1] is call
        assert out[1].stop_reason == "tool_use"

    def test_the_input_is_never_mutated(self):
        thinking = _signed_thinking()
        assistant = AssistantMessage(content=[thinking, TextContent(text="t")])
        msgs = [_user("q"), assistant]
        out = strip_reasoning(msgs)
        assert out is not msgs
        assert msgs[1] is assistant
        assert assistant.content[0] is thinking
        assert len(assistant.content) == 2

    def test_messages_without_reasoning_pass_through_by_identity(self):
        plain = AssistantMessage(content=[TextContent(text="t")])
        user = _user("q")
        summary = CompactionSummaryMessage(summary="S")
        result = ToolResultMessage(tool_call_id="c", content=[TextContent(text="r")])
        out = strip_reasoning([summary, user, plain, result])
        assert len(out) == 4
        assert all(a is b for a, b in zip(out, [summary, user, plain, result]))

    def test_an_assistant_left_with_nothing_is_kept_empty(self):
        only = AssistantMessage(content=[_signed_thinking()], stop_reason="end_turn")
        out = strip_reasoning([_user("q"), only])
        assert len(out) == 2
        assert isinstance(out[1], AssistantMessage)
        assert out[1].content == []

    def test_an_empty_list(self):
        assert strip_reasoning([]) == []


@pytest.mark.usefixtures("_no_tool_server")
class TestThinkingAcrossCompaction:
    """A kept tail loses its thinking blocks when the provider binds them.

    Anthropic's signature is bound to the prefix it was produced under, so a
    block kept across a cut fails the next request with a 400. A provider whose
    reasoning is not bound (OpenRouter's) keeps its tail as it was. The
    background placement is covered in `test_background_compaction.py`.
    """

    def _proactive(self, tmp_path, bound):
        return _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            turns=[_thinking_tool_turn(), _summary_turn(), _final_turn()],
            reasoning_bound_to_prefix=bound,
        )

    def _overflow(self, tmp_path, bound):
        overflow = AssistantMessage(
            stop_reason="error", error_message="API Error: 400 context length exceeded"
        )
        # A window the first turn does not trip, so only the overflow cuts,
        # and the bulky first turn is what fills the recent budget, so the cut
        # keeps it and its tool result.
        return _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            turns=[
                _thinking_tool_turn(usage=Usage(input_tokens=20, output_tokens=10)),
                overflow,
                _summary_turn(),
                _final_turn(),
            ],
            reasoning_bound_to_prefix=bound,
            context_window=200_000,
        )

    def test_the_proactive_cut_strips_the_kept_tail(self, tmp_path):
        result, provider, records = self._proactive(tmp_path, True)
        assert result.success is True, result.result_text
        (_first, after), _summary = _split_calls(provider)
        cut = _assert_one_compaction(records, "proactive")
        assert cut["cut_index"] == 1
        # The assistant turn was kept, with its call, and only lost its thinking.
        assert _kept_tool_calls(after["messages"]) == ["c1"]
        assert "z" * 100 in str(after["messages"])
        assert _thinking_blocks(after["messages"]) == []

    def test_the_proactive_cut_keeps_an_unbound_tail(self, tmp_path):
        _result, provider, _records = self._proactive(tmp_path, False)
        (_first, after), _summary = _split_calls(provider)
        (kept,) = _thinking_blocks(after["messages"])
        assert kept.details[0]["signature"] == "sig-1"

    def test_a_provider_that_does_not_say_keeps_its_tail(self, tmp_path):
        _result, provider, _records = self._proactive(tmp_path, None)
        (_first, after), _summary = _split_calls(provider)
        assert len(_thinking_blocks(after["messages"])) == 1

    def test_the_overflow_recovery_strips_the_kept_tail(self, tmp_path):
        result, provider, records = self._overflow(tmp_path, True)
        assert result.success is True, result.result_text
        main, _summary = _split_calls(provider, expected=4)
        compaction = _assert_one_compaction(records, "overflow")
        assert compaction["ok"] is True
        continued = main[-1]
        assert _kept_tool_calls(continued["messages"]) == ["c1"]
        assert _thinking_blocks(continued["messages"]) == []
        # The initial request and the failed turn are the two dropped; the
        # kept assistant does not count as dropped for losing its reasoning.
        assert compaction["messages_dropped"] == 2

    def test_the_overflow_recovery_keeps_an_unbound_tail(self, tmp_path):
        _result, provider, records = self._overflow(tmp_path, False)
        main, _summary = _split_calls(provider, expected=4)
        assert _kept_tool_calls(main[-1]["messages"]) == ["c1"]
        assert len(_thinking_blocks(main[-1]["messages"])) == 1
        compaction = _assert_one_compaction(records, "overflow")
        assert compaction["messages_dropped"] == 2


# --------------------------------------------------------------------------- #
# The fixed prefix: what no cut can free (ISSUE-1321)
# --------------------------------------------------------------------------- #


def _sized_tool_turn(n: int, *, chars: int, input_tokens: int) -> AssistantMessage:
    """A tool turn of a chosen size, reporting the request it was sent.

    ``chars`` sets its chars/4 estimate once it sits in the history, and
    ``input_tokens`` what its own request cost: the fixed prefix plus the
    messages ahead of it.
    """
    return AssistantMessage(
        content=[
            TextContent(text="q" * chars),
            ToolCallContent(
                id=f"c{n}",
                name="Write",
                arguments={"file_path": f"out{n}.txt", "content": "hi"},
            ),
        ],
        usage=Usage(input_tokens=input_tokens, output_tokens=10),
        stop_reason="tool_use",
    )


def _error_kinds(records) -> list[str]:
    return [r["kind"] for r in records if r["type"] == "error"]


def _ok_result(call_id: str) -> ToolResultMessage:
    return ToolResultMessage(
        tool_call_id=call_id, tool_name="Write", content=[TextContent(text="ok")]
    )


class TestTheFixedPrefixHelpers:
    def test_the_prefix_is_the_first_request_less_its_messages(self):
        msgs = [
            _user("a" * 400),
            _assistant("b", usage=Usage(input_tokens=1100, output_tokens=7)),
        ]
        assert measure_fixed_prefix(msgs) == 1000

    def test_a_dense_first_message_is_not_charged_to_the_prefix_past_the_ceiling(self):
        # 3000 chars of Japanese estimate 750 tokens and cost far more, so the
        # raw measurement charges the difference to the prefix.
        msgs = [
            _user("日本語" * 1000),
            _assistant("b", usage=Usage(input_tokens=4000)),
        ]
        assert measure_fixed_prefix(msgs) == 3250
        ceiling = fixed_prefix_ceiling("s" * 400, None)
        assert ceiling == 400
        assert measure_fixed_prefix(msgs, ceiling=ceiling) == 400

    def test_the_ceiling_counts_the_tool_schemas(self):
        from istota.llm.types import ToolSchema

        bare = fixed_prefix_ceiling("s" * 400, None)
        tools = [ToolSchema(name="Write", description="d" * 400)]
        assert fixed_prefix_ceiling("s" * 400, tools) > bare + 400

    def test_no_reported_turn_means_no_measurement(self):
        assert measure_fixed_prefix([_user("a"), _assistant("b")]) is None

    def test_a_failed_turn_is_not_measured(self):
        failed = AssistantMessage(
            stop_reason="error", usage=Usage(input_tokens=9000), error_message="x"
        )
        ok = _assistant("b", usage=Usage(input_tokens=600))
        # The failed turn is still in the history the good one was sent with.
        assert measure_fixed_prefix([_user("a" * 400), failed, ok]) == 600 - 100 - 1

    def test_density_reads_dense_content_from_the_last_report(self):
        # 400 chars estimate 100 tokens; the request reported 250 more than
        # the 1000-token prefix, so the history is 2.5 times its estimate.
        msgs = [_user("a" * 400), _assistant("b", usage=Usage(input_tokens=1250))]
        assert measure_token_density(msgs, 1000) == pytest.approx(2.5)

    def test_density_never_shrinks_an_estimate(self):
        msgs = [_user("a" * 4000), _assistant("b", usage=Usage(input_tokens=1100))]
        assert measure_token_density(msgs, 1000) == 1.0

    def test_the_tail_shrinks_to_the_room_left(self):
        assert fit_keep_recent_tokens(
            threshold=1500, prefix=900, summary_tokens=250, keep_recent_tokens=550
        ) == 350
        assert fit_keep_recent_tokens(
            threshold=1500, prefix=900, summary_tokens=250,
            keep_recent_tokens=550, density=2.0,
        ) == 175

    def test_no_room_means_no_tail(self):
        assert fit_keep_recent_tokens(
            threshold=750, prefix=700, summary_tokens=125, keep_recent_tokens=500
        ) == 0

    def test_a_summary_update_is_held_at_the_previous_plus_a_quarter(self):
        assert summary_allowance_tokens(None, 2000) == 250
        assert summary_allowance_tokens("s" * 40_000, 2000) == 12_500

    def test_the_cut_moves_past_a_message_that_would_overshoot(self):
        msgs = [
            _user("p"),
            _sized_tool_turn(1, chars=1200, input_tokens=0), _ok_result("c1"),
            _sized_tool_turn(2, chars=1200, input_tokens=0), _ok_result("c2"),
        ]
        # From 1 the tail is about 625 and lands at 1775; from 3 it is about
        # 313 and lands at 1463. Index 2 is a tool result and never a cut.
        assert fit_cut_point(
            msgs, 1, threshold=1500, prefix=900, summary_tokens=250
        ) == 3

    def test_an_image_pin_is_held_beside_the_summary(self):
        msgs = [
            _user("p"),
            _sized_tool_turn(1, chars=1200, input_tokens=0), _ok_result("c1"),
            _sized_tool_turn(2, chars=1200, input_tokens=0), _ok_result("c2"),
        ]
        pin = UserMessage(content=[ImageContent(data="x", media_type="image/png")])
        # From 3 the landing is about 1463 without the pin and about 2663
        # with its ~1200 tokens, so no cut fits.
        assert fit_cut_point(
            msgs, 1, threshold=1500, prefix=900, summary_tokens=250, pin=pin
        ) == 0

    def test_no_fitting_cut_is_zero(self):
        msgs = [_user("p"), _assistant("b" * 4000)]
        assert fit_cut_point(
            msgs, 1, threshold=1500, prefix=900, summary_tokens=250
        ) == 0


@pytest.mark.usefixtures("_no_tool_server")
class TestTheFixedPrefixBoundsCompaction:
    """ISSUE-1321: the system prompt and tools are part of every request.

    The kept tail was sized from the raw window and nothing checked where a
    cut would land, so when prefix + summary + tail was already over the
    threshold every boundary compacted again, paying for a summary and
    dropping one more result.
    """

    def _run(self, tmp_path, turns, window):
        return _run_compacting_task(
            tmp_path,
            composed=_composed_file(tmp_path),
            prompt=REQUEST_SENTINEL,
            turns=turns,
            context_window=window,
            compaction_keep_recent_tokens=0,
        )

    def test_a_prefix_that_leaves_no_room_pays_for_no_summary(self, tmp_path):
        # Window 1000: threshold 750, summary allowance 125, prefix about 700.
        turns = [
            _sized_tool_turn(1, chars=2400, input_tokens=707),
            _sized_tool_turn(2, chars=2400, input_tokens=1320),
            _sized_tool_turn(3, chars=2400, input_tokens=1933),
            _final_turn(),
        ]
        result, provider, records = self._run(tmp_path, turns, 1000)
        assert result.success is True, result.result_text
        assert len(provider.calls) == 4
        assert [c for c in provider.calls if not c["tools"]] == []
        assert [r for r in records if r["type"] == "compaction"] == []
        # Said once, at the first boundary over the threshold.
        assert _error_kinds(records) == ["compaction_unfit"]

    def test_a_prefix_over_the_threshold_is_reported(self, tmp_path):
        turns = [_sized_tool_turn(1, chars=2400, input_tokens=820), _final_turn()]
        result, provider, records = self._run(tmp_path, turns, 1000)
        assert result.success is True, result.result_text
        assert [c for c in provider.calls if not c["tools"]] == []
        assert _error_kinds(records) == ["prefix_over_window", "compaction_unfit"]

    def test_the_cut_lands_the_next_request_below_the_threshold(self, tmp_path):
        # Window 2000: threshold 1500, summary allowance 250, prefix about
        # 900, so a kept tail has about 350 tokens. Each turn is about 311.
        turns = [
            _sized_tool_turn(1, chars=1200, input_tokens=907),
            _sized_tool_turn(2, chars=1200, input_tokens=1220),
            _sized_tool_turn(3, chars=1200, input_tokens=1533),
            _summary_turn(),
            _final_turn(),
        ]
        result, provider, records = self._run(tmp_path, turns, 2000)
        assert result.success is True, result.result_text
        main = [c for c in provider.calls if c["tools"]]
        cut = _assert_one_compaction(records, "proactive")
        assert cut["ok"] is True
        # Everything but the newest turn and its result goes.
        assert cut["cut_index"] == 5
        prefix = 907 - sum(_msg_tokens(m) for m in main[0]["messages"])
        after = main[-1]["messages"]
        assert prefix + sum(_msg_tokens(m) for m in after) < 1500
