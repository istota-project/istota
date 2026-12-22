"""Stage 3 — reactive overflow-recovery compaction in the native brain.

When a turn exceeds the context window mid-task, the provider returns a
context-length error classified ``is_context_overflow``. ``_RetryingProvider``
does not retry it, the loop ends ``stop_reason="error"``, and today the task
fails. This stage wires a bounded (≤2) recovery: force-compact the accumulated
transcript and ``run_agent_loop_continue`` from the summary, sharing the task's
wall-clock deadline.
"""

from collections.abc import AsyncIterator

from istota.brain import BrainRequest
from istota.brain import native as native_mod
from istota.brain.native import (
    NativeBrain,
    _aggressive_cut,
    _build_recovery_context,
)
from istota.config import NativeBrainConfig
from istota.llm.provider import StreamDone, StreamError, StreamStart, TextDelta
from istota.llm.types import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    Usage,
)


def _req(prompt, cwd, model="claude-sonnet-4-6", timeout=30):
    return BrainRequest(
        prompt=prompt,
        allowed_tools=[],
        cwd=cwd,
        env={},
        timeout_seconds=timeout,
        model=model,
    )


def _brain(provider, **cfg):
    return NativeBrain(NativeBrainConfig(model="claude-sonnet-4-6", **cfg), provider=provider)


class _ScriptedProvider:
    """Pops one scripted behavior per ``stream`` call.

    Each behavior is ``("overflow", msg)`` → a context-length StreamError, or
    ``("done", text)`` → a successful completion. Compaction's summary call and
    the loop / continue turns all draw from the same script in call order.
    """

    def __init__(self, behaviors):
        self.behaviors = list(behaviors)
        self.calls = 0
        self.prompts: list[str] = []
        self.requests: list[list] = []
        self.max_tokens: list[int] = []

    async def stream(
        self, system_prompt, messages, tools, *, model="", max_tokens=16384, **kw
    ) -> AsyncIterator:
        self.calls += 1
        self.requests.append(list(messages))
        self.max_tokens.append(max_tokens)
        # Record the last user message text (the compaction summary call passes
        # the whole serialized conversation as one user message).
        try:
            self.prompts.append(messages[-1].content[0].text)
        except Exception:  # noqa: BLE001
            self.prompts.append("")
        kind, payload = self.behaviors.pop(0) if self.behaviors else ("done", "")
        yield StreamStart()
        # Any non-"done" kind (overflow / transient) surfaces as a pre-commit
        # StreamError carrying ``payload`` as the message — classify_error then
        # decides overflow-vs-transient from the text. "length" completes but
        # stops at the output cap.
        if kind not in ("done", "length"):
            yield StreamError(
                message=AssistantMessage(stop_reason="error", error_message=payload)
            )
        else:
            yield TextDelta(text=payload)
            yield StreamDone(
                message=AssistantMessage(
                    content=[TextContent(text=payload)],
                    usage=Usage(input_tokens=10, output_tokens=5),
                    stop_reason="max_tokens" if kind == "length" else "end_turn",
                )
            )


_OVERFLOW = ("overflow", "HTTP 400: context length exceeded")


class _SummaryProvider:
    """Always yields a fixed summary completion (for compaction unit tests)."""

    async def stream(self, system_prompt, messages, tools, *, model="", max_tokens=16384, **kw):
        yield StreamDone(
            message=AssistantMessage(
                content=[TextContent(text="SUMMARY")], stop_reason="end_turn"
            )
        )


def _convert(msgs):
    # minimal identity convert for the helper unit tests
    from istota.session.messages import CompactionSummaryMessage

    out = []
    for m in msgs:
        if isinstance(m, (UserMessage, AssistantMessage, ToolResultMessage)):
            out.append(m)
        elif isinstance(m, CompactionSummaryMessage):
            out.append(UserMessage(content=[TextContent(text=m.summary)]))
    return out


class TestRecoveryEndToEnd:
    def test_overflow_then_success_completes(self, tmp_path, monkeypatch):
        spy = {"continue": 0}
        real_continue = native_mod.run_agent_loop_continue

        async def _spy_continue(*a, **k):
            spy["continue"] += 1
            return await real_continue(*a, **k)

        monkeypatch.setattr(native_mod, "run_agent_loop_continue", _spy_continue)

        provider = _ScriptedProvider(
            [_OVERFLOW, ("done", "SUMMARY"), ("done", "Recovered answer.")]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is True
        assert result.result_text == "Recovered answer."
        assert spy["continue"] == 1  # recovery entered exactly once
        # usage spans the recovered segment
        assert result.usage.billed_input_tokens > 0

    def test_a_cap_too_large_for_the_window_recovers_with_the_same_cap(self, tmp_path):
        # Anthropic's text for input plus `max_tokens` past the window.
        refusal = (
            "HTTP 400: input length and `max_tokens` exceed context limit: "
            "35000 + 10000 > 40000"
        )
        provider = _ScriptedProvider(
            [("overflow", refusal), ("done", "SUMMARY"), ("done", "Recovered answer.")]
        )
        result = _brain(provider, context_window=40_000).execute(_req("hi", tmp_path))
        assert result.success is True, result.result_text
        assert result.result_text == "Recovered answer."
        assert provider.max_tokens == [10_000, 10_000, 10_000]

    def test_the_recovery_request_carries_no_contentless_assistant_turn(self, tmp_path):
        # ISSUE-1161: the failed turn has no content and no tool calls, and
        # went on the wire as {"role": "assistant", "content": null}.
        from istota.llm.openai_compat import OpenAICompatibleProvider

        provider = _ScriptedProvider(
            [_OVERFLOW, ("done", "SUMMARY"), ("done", "Recovered answer.")]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success, result.result_text
        continue_request = provider.requests[-1]
        wire = [OpenAICompatibleProvider._message_to_wire(m) for m in continue_request]
        empty = [
            w for w in wire
            if w["role"] == "assistant" and not w.get("content") and not w.get("tool_calls")
        ]
        assert empty == []
        # The nudge is not appended after the user's own request.
        assert [w["role"] for w in wire] == ["user", "user"]
        assert "hi" in str(wire[-1]["content"])

    def test_budget_exhausted_returns_error(self, tmp_path, monkeypatch):
        spy = {"continue": 0}
        real_continue = native_mod.run_agent_loop_continue

        async def _spy_continue(*a, **k):
            spy["continue"] += 1
            return await real_continue(*a, **k)

        monkeypatch.setattr(native_mod, "run_agent_loop_continue", _spy_continue)

        # Overflows forever; compaction summaries interleave. After 2 recovery
        # attempts the brain gives up.
        provider = _ScriptedProvider(
            [
                _OVERFLOW,
                ("done", "SUMMARY"),
                _OVERFLOW,
                ("done", "SUMMARY"),
                _OVERFLOW,
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is False
        assert result.stop_reason == "error"
        assert "context length" in result.result_text
        assert spy["continue"] == 2  # exactly two recovery attempts

    def test_empty_summary_fails_with_overflow_error(self, tmp_path, monkeypatch):
        # NB-10: if compaction produces no summary (the summary request itself
        # overflowed, no prior summary to fall back on), the brain must fail with
        # the overflow error rather than continue with the user's request gone.
        spy = {"continue": 0}
        real_continue = native_mod.run_agent_loop_continue

        async def _spy_continue(*a, **k):
            spy["continue"] += 1
            return await real_continue(*a, **k)

        monkeypatch.setattr(native_mod, "run_agent_loop_continue", _spy_continue)

        # overflow, then the compaction summary call returns empty text.
        provider = _ScriptedProvider([_OVERFLOW, ("done", "")])
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is False
        assert result.stop_reason == "error"
        assert "context length" in result.result_text  # the original overflow cause
        assert spy["continue"] == 0  # never continued with an empty summary

    def test_a_summary_cut_at_the_output_cap_is_never_continued_on(self, tmp_path, monkeypatch):
        spy = {"continue": 0}
        real_continue = native_mod.run_agent_loop_continue

        async def _spy_continue(*a, **k):
            spy["continue"] += 1
            return await real_continue(*a, **k)

        monkeypatch.setattr(native_mod, "run_agent_loop_continue", _spy_continue)

        provider = _ScriptedProvider([_OVERFLOW, ("length", "## Goal\nhalf a summ")])
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is False
        assert result.stop_reason == "error"
        assert "context length" in result.result_text
        assert spy["continue"] == 0

    def test_a_failed_summary_with_a_previous_one_still_fails(self, tmp_path, monkeypatch):
        # The previous summary predates every turn the second cut would drop,
        # so it cannot stand in for them. The run used to continue on it.
        spy = {"continue": 0}
        real_continue = native_mod.run_agent_loop_continue

        async def _spy_continue(*a, **k):
            spy["continue"] += 1
            return await real_continue(*a, **k)

        monkeypatch.setattr(native_mod, "run_agent_loop_continue", _spy_continue)

        provider = _ScriptedProvider(
            [
                _OVERFLOW,
                ("done", "SUMMARY"),
                _OVERFLOW,
                ("refused", "HTTP 400: summary request refused"),
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is False
        assert result.stop_reason == "error"
        assert "context length" in result.result_text
        assert spy["continue"] == 1
        assert provider.calls == 4

    def test_transient_error_during_compaction_is_retried(self, tmp_path, monkeypatch):
        # NB-10: compaction runs through the retrying provider, so a transient
        # 429 during the summary call is retried instead of failing the recovery.
        monkeypatch.setattr(native_mod, "_API_RETRY_BASE_DELAY", 0.0)
        spy = {"continue": 0}
        real_continue = native_mod.run_agent_loop_continue

        async def _spy_continue(*a, **k):
            spy["continue"] += 1
            return await real_continue(*a, **k)

        monkeypatch.setattr(native_mod, "run_agent_loop_continue", _spy_continue)

        provider = _ScriptedProvider(
            [
                _OVERFLOW,                              # initial turn overflows
                ("transient", "HTTP 429: rate limited"),  # summary call: transient
                ("done", "SUMMARY"),                    # summary call retried → ok
                ("done", "Recovered answer."),          # continue
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is True
        assert result.result_text == "Recovered answer."
        assert spy["continue"] == 1

    def test_non_overflow_error_not_recovered(self, tmp_path, monkeypatch):
        spy = {"continue": 0}
        real_continue = native_mod.run_agent_loop_continue

        async def _spy_continue(*a, **k):
            spy["continue"] += 1
            return await real_continue(*a, **k)

        monkeypatch.setattr(native_mod, "run_agent_loop_continue", _spy_continue)

        provider = _ScriptedProvider([("overflow", "HTTP 400: content policy refused")])
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is False
        assert spy["continue"] == 0  # a non-overflow error is not recovered


class TestAggressiveCut:
    def test_returns_user_anchor_directly(self):
        # A UserMessage is a safe tail start — return it as-is.
        transcript = [
            AssistantMessage(content=[TextContent(text="a0")]),
            UserMessage(content=[TextContent(text="u")]),
            AssistantMessage(content=[TextContent(text="a2")], stop_reason="error"),
        ]
        assert _aggressive_cut(transcript) == 1  # the user message

    def test_advances_past_trailing_tool_result_to_avoid_orphan(self):
        # The most recent anchor is a tool_result; the cut advances forward past
        # it so the kept tail never begins with an orphaned result — the owning
        # assistant + result both land in the compacted prefix.
        transcript = [
            UserMessage(content=[TextContent(text="u")]),
            AssistantMessage(content=[ToolCallContent(id="c", name="Bash")]),
            ToolResultMessage(tool_call_id="c", content=[TextContent(text="r")]),
            AssistantMessage(content=[TextContent(text="a2")], stop_reason="error"),
        ]
        assert _aggressive_cut(transcript) == 3  # advanced past the tool_result

    def test_backs_up_when_tool_result_is_last(self):
        # Anchor is a trailing tool_result with no newer message: forward-advance
        # runs off the end, so back up to keep the owning assistant — the tail
        # stays [assistant(+call), result], never an orphan.
        transcript = [
            UserMessage(content=[TextContent(text="u")]),
            AssistantMessage(content=[ToolCallContent(id="c", name="Bash")]),
            ToolResultMessage(tool_call_id="c", content=[TextContent(text="r")]),
        ]
        cut = _aggressive_cut(transcript)
        assert cut == 1  # backs up to the owning assistant
        assert not isinstance(transcript[cut], ToolResultMessage)

    def test_no_user_or_tool_result_compacts_everything(self):
        transcript = [
            AssistantMessage(content=[TextContent(text="a")]),
            AssistantMessage(content=[TextContent(text="b")]),
        ]
        assert _aggressive_cut(transcript) == len(transcript)


class TestBuildRecoveryContext:
    async def test_nudge_appended_when_tail_ends_on_assistant(self, tmp_path):
        transcript = [
            UserMessage(content=[TextContent(text="hi")]),
            AssistantMessage(content=[TextContent(text="partial")], stop_reason="end_turn"),
        ]
        ctx, _outcome = await _build_recovery_context(
            transcript, "sys", None, None, None, _SummaryProvider(), "m", _convert
        )
        last = ctx.messages[-1]
        assert isinstance(last, UserMessage)
        assert "compacted" in last.content[0].text
        # continue must not raise on this context
        from istota.agent.loop import run_agent_loop_continue

        async def _sink(_e):
            pass

        # the continue would call the provider; _SummaryProvider answers cleanly
        await run_agent_loop_continue(
            ctx,
            _loop_config(_SummaryProvider(), _convert),
            _sink,
        )

    async def test_the_failed_turn_is_dropped_and_needs_no_nudge(self, tmp_path):
        # ISSUE-1161: the errored turn is not kept, so the tail ends on the
        # user's request and continues from it.
        failed = AssistantMessage(content=[], stop_reason="error", error_message="overflow")
        transcript = [UserMessage(content=[TextContent(text="hi")]), failed]
        ctx, _outcome = await _build_recovery_context(
            transcript, "sys", None, None, None, _SummaryProvider(), "m", _convert
        )
        assert failed not in ctx.messages
        last = ctx.messages[-1]
        assert isinstance(last, UserMessage)
        assert last.content[0].text == "hi"

    async def test_a_tail_left_empty_still_ends_on_the_nudge(self, tmp_path):
        # A large tool result puts the cut past it, onto the failed turn; with
        # that turn dropped the tail is empty and the summary alone would be
        # sent with nothing asking the model to go on.
        from istota.brain.native import _RECOVERY_NUDGE
        from istota.session.messages import CompactionSummaryMessage

        transcript = [
            UserMessage(content=[TextContent(text="read the log")]),
            AssistantMessage(content=[ToolCallContent(id="c", name="Read")], stop_reason="tool_use"),
            ToolResultMessage(tool_call_id="c", content=[TextContent(text="x" * 200_000)]),
            AssistantMessage(content=[], stop_reason="error", error_message="overflow"),
        ]
        ctx, _outcome = await _build_recovery_context(
            transcript, "sys", None, None, None, _SummaryProvider(), "m", _convert,
            keep_recent_tokens=20_000,
        )
        assert isinstance(ctx.messages[-2], CompactionSummaryMessage)
        assert ctx.messages[-1].content[0].text == _RECOVERY_NUDGE

    def test_conversion_drops_errored_and_aborted_turns(self):
        brain = _brain(_SummaryProvider())
        kept = AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")
        msgs = [
            UserMessage(content=[TextContent(text="hi")]),
            kept,
            AssistantMessage(content=[], stop_reason="error", error_message="boom"),
            AssistantMessage(content=[TextContent(text="half")], stop_reason="aborted"),
        ]
        wire = brain._convert_to_llm(msgs)
        assert [m for m in wire if isinstance(m, AssistantMessage)] == [kept]

    async def test_cut_zero_uses_aggressive_fallback(self, tmp_path):
        # Small messages → find_cut_point returns 0 → aggressive fallback. The
        # tool exchange (call + result) is folded into the summary, so the kept
        # tail never begins with an orphaned tool_result that conversion would
        # silently drop.
        transcript = [
            UserMessage(content=[TextContent(text="u")]),
            AssistantMessage(content=[ToolCallContent(id="c", name="Bash")]),
            ToolResultMessage(tool_call_id="c", content=[TextContent(text="r")]),
            AssistantMessage(content=[TextContent(text="")], stop_reason="error"),
        ]
        ctx, _outcome = await _build_recovery_context(
            transcript, "sys", None, None, None, _SummaryProvider(), "m", _convert
        )
        from istota.session.messages import CompactionSummaryMessage

        assert isinstance(ctx.messages[0], CompactionSummaryMessage)
        # The kept tail does not start on a tool_result (no orphan).
        tail = ctx.messages[1:]
        assert not (tail and isinstance(tail[0], ToolResultMessage))

        # And it survives the brain's real conversion: sanitize_tool_pairs has no
        # orphaned result to drop, so every ToolResultMessage that reaches the
        # wire still has its owning tool_call.
        brain = _brain(_SummaryProvider())
        wire = brain._convert_to_llm(ctx.messages)
        seen_calls = {
            c.id
            for m in wire
            if isinstance(m, AssistantMessage)
            for c in m.tool_calls
        }
        for m in wire:
            if isinstance(m, ToolResultMessage):
                assert m.tool_call_id in seen_calls


def _loop_config(provider, convert):
    from istota.agent.types import AgentLoopConfig

    return AgentLoopConfig(provider=provider, model="m", convert_to_llm=convert)
