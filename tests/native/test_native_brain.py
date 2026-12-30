"""NativeBrain — the Brain-protocol adapter over the three-layer stack."""

import asyncio
import contextlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import patch

import pytest

from istota import db
from istota.brain import BrainRequest, make_brain
from istota.brain._events import TextEvent
from istota.brain.native import NativeBrain
from istota.config import BrainConfig, NativeBrainConfig
from istota.llm.catalog import get_model_info, set_model_overrides
from istota.llm.provider import (
    StreamDone,
    StreamError,
    StreamStart,
    TextDelta,
    ThinkingDelta,
)
from istota.llm.types import (
    AssistantMessage,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
)

from ._mock_provider import MockProvider


def _req(prompt: str, cwd: Path, tools: list[str] | None = None) -> BrainRequest:
    return BrainRequest(
        prompt=prompt,
        allowed_tools=tools if tools is not None else [],
        cwd=cwd,
        env={},
        timeout_seconds=30,
        model="claude-sonnet-4-6",
    )


def _brain(provider, **cfg) -> NativeBrain:
    config = NativeBrainConfig(model="claude-sonnet-4-6", **cfg)
    return NativeBrain(config, provider=provider)


class TestTextCompletion:
    def test_simple_completion(self, tmp_path):
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="Hello there.")],
                    usage=Usage(input_tokens=100, output_tokens=10),
                    stop_reason="end_turn",
                )
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is True
        assert result.result_text == "Hello there."
        assert result.stop_reason == "completed"

    def test_usage_accumulated(self, tmp_path):
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="done")],
                    usage=Usage(input_tokens=200, output_tokens=20),
                    stop_reason="end_turn",
                )
            ]
        )
        result = _brain(provider).execute(_req("go", tmp_path))
        assert result.usage is not None
        # `BrainUsage.billed_input_tokens` excludes cache reads; this turn had
        # none, so it equals the provider's inclusive `prompt_tokens`.
        assert result.usage.billed_input_tokens == 200
        assert result.usage.output_tokens == 20
        assert result.usage.turns == 1

    def test_reported_cost_captured_when_turn_has_no_tokens(self, tmp_path):
        # A costed turn that reports zero token counts (some OpenRouter
        # free/BYOK responses) must still contribute its charge — the usage
        # gate accepts total_tokens>0 OR a reported cost.
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="done")],
                    usage=Usage(cost_usd=0.007),
                    stop_reason="end_turn",
                )
            ]
        )
        result = _brain(provider).execute(_req("go", tmp_path))
        assert result.usage is not None
        assert result.usage.cost_usd == 0.007
        assert result.usage.turns == 1

    @pytest.mark.parametrize("cfg, sent", [({}, 32000), ({"max_tokens": 8000}, 8000)])
    def test_request_carries_the_configured_output_cap(self, tmp_path, cfg, sent):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        _brain(provider, **cfg).execute(_req("hi", tmp_path))
        assert provider.calls[0]["max_tokens"] == sent

    @pytest.mark.parametrize(
        "override, cfg, sent",
        [
            ({"output_cap": 64000, "context_window": 1_000_000}, {}, 64000),
            ({"max_output_tokens": 8192}, {}, 8192),
            ({"context_window": 32768}, {}, 8192),
            ({"output_cap": 64000}, {"context_window": 40000}, 10000),
        ],
        ids=["per-model-cap", "model-limit", "model-window", "configured-window"],
    )
    def test_request_cap_follows_the_model_record(self, tmp_path, override, cfg, sent):
        set_model_overrides({"claude-sonnet-4-6": override})
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        _brain(provider, **cfg).execute(_req("hi", tmp_path))
        assert provider.calls[0]["max_tokens"] == sent

    def test_a_catalogue_swap_mid_attempt_does_not_change_the_cap(self, tmp_path):
        class _SwappingProvider(MockProvider):
            async def stream(self, *args, **kw):
                set_model_overrides({"claude-sonnet-4-6": {"output_cap": 5000}})
                async for event in super().stream(*args, **kw):
                    yield event

        set_model_overrides({"claude-sonnet-4-6": {"output_cap": 20000}})
        call = ToolCallContent(
            id="c1", name="Write", arguments={"file_path": "out.txt", "content": "hi"}
        )
        provider = _SwappingProvider(
            [
                AssistantMessage(content=[call], stop_reason="tool_use"),
                AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn"),
            ]
        )
        _brain(provider).execute(_req("go", tmp_path, tools=["Write"]))
        assert [c["max_tokens"] for c in provider.calls] == [20000, 20000]
        assert get_model_info("claude-sonnet-4-6").output_cap == 5000

    def test_a_catalogue_swap_mid_attempt_does_not_change_the_window(self, tmp_path):
        # The cap was bounded by the first window; judged against a smaller one
        # it could pass the whole window and compaction would run every turn.
        class _SwappingProvider(MockProvider):
            async def stream(self, *args, **kw):
                set_model_overrides({"claude-sonnet-4-6": {"context_window": 100_000}})
                async for event in super().stream(*args, **kw):
                    yield event

        set_model_overrides({"claude-sonnet-4-6": {"context_window": 1_000_000}})
        call = ToolCallContent(
            id="c1", name="Write", arguments={"file_path": "out.txt", "content": "hi"}
        )
        provider = _SwappingProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="z" * 20_000), call],
                    usage=Usage(input_tokens=20, output_tokens=300_000),
                    stop_reason="tool_use",
                ),
                AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn"),
            ]
        )
        result = _brain(provider, compaction_keep_recent_tokens=3000).execute(
            _req("go", tmp_path, tools=["Write"])
        )
        assert result.result_text == "ok"
        # A summary call would be a third, with no tools.
        assert [bool(c["tools"]) for c in provider.calls] == [True, True]

    @pytest.mark.parametrize(
        "override, limit",
        [({"max_output_tokens": 8192}, "model"), ({"context_window": 32768}, "window")],
    )
    def test_a_lowered_cap_is_logged_once_with_its_limit(
        self, tmp_path, caplog, override, limit
    ):
        set_model_overrides({"claude-sonnet-4-6": override})
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        with caplog.at_level("INFO", logger="istota.brain.native"):
            _brain(provider).execute(_req("hi", tmp_path))
        lines = [r.getMessage() for r in caplog.records if "output cap" in r.getMessage()]
        assert len(lines) == 1
        for part in ("claude-sonnet-4-6", "32000", "8192", f"limit={limit}"):
            assert part in lines[0]

    def test_an_unlowered_cap_is_not_logged(self, tmp_path, caplog):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        with caplog.at_level("INFO", logger="istota.brain.native"):
            _brain(provider).execute(_req("hi", tmp_path))
        assert not [r for r in caplog.records if "output cap" in r.getMessage()]

    def test_max_tokens_truncation_marker(self, tmp_path):
        # NB-15: a final answer cut off at the output-token cap is delivered with
        # a visible marker, not as a clean completion.
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="The answer is fo")],
                    usage=Usage(input_tokens=10, output_tokens=5),
                    stop_reason="max_tokens",
                )
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is True
        assert "The answer is fo" in result.result_text
        assert "truncated" in result.result_text.lower()


    def test_content_filter_marker(self, tmp_path):
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="partial")],
                    usage=Usage(input_tokens=10, output_tokens=2),
                    stop_reason="content_filter",
                )
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert "partial" in result.result_text
        assert "content filter" in result.result_text.lower()

    def test_max_tokens_empty_is_failure(self, tmp_path):
        # A truncation that produced *no* answer content — a reasoning model
        # that spent the whole output-token budget on thinking and emitted
        # nothing — must fail (not silently succeed with an empty result), so
        # the executor's retry path engages and the empty reply is never
        # delivered or archived as a completed task.
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[ThinkingContent(thinking="(reasoning only, no answer)")],
                    usage=Usage(input_tokens=10, output_tokens=16384),
                    stop_reason="max_tokens",
                )
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is False
        assert result.stop_reason == "error"
        assert result.result_text.strip()  # non-empty, informative
        assert "truncated" in result.result_text.lower()
        assert "output token" in result.result_text.lower()

    def test_max_tokens_after_a_text_turn_keeps_the_partial(self, tmp_path):
        """NB-15 must survive the ISSUE-211 final-turn rule: the run produced
        an answer, the *final* turn was the empty truncated one. Failing here
        would discard the partial and burn all three attempts on a reasoning
        model that reliably exhausts its output budget."""
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[
                        TextContent(text="Partial analysis so far."),
                        ToolCallContent(
                            id="c1",
                            name="Write",
                            arguments={"file_path": "out.txt", "content": "hi"},
                        ),
                    ],
                    stop_reason="tool_use",
                ),
                AssistantMessage(
                    content=[ThinkingContent(thinking="(all budget on thinking)")],
                    usage=Usage(input_tokens=10, output_tokens=16384),
                    stop_reason="max_tokens",
                ),
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path, tools=["Write"]))
        assert result.success is True
        assert "Partial analysis so far." in result.result_text
        assert "truncated" in result.result_text.lower()

    def test_content_filter_empty_is_failure(self, tmp_path):
        # Same contract as max_tokens: a content-filter clip that yielded no
        # content is a failure, not an empty success.
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[],
                    usage=Usage(input_tokens=10, output_tokens=0),
                    stop_reason="content_filter",
                )
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is False
        assert result.stop_reason == "error"
        assert "content filter" in result.result_text.lower()

    def test_clean_completion_has_no_marker(self, tmp_path):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="all good")], stop_reason="end_turn")]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.result_text == "all good"

    def test_system_prompt_from_custom_file(self, tmp_path):
        sysfile = tmp_path / "sys.md"
        sysfile.write_text("You are a test bot.")
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        req = _req("hi", tmp_path)
        req.custom_system_prompt_path = sysfile
        _brain(provider).execute(req)
        # Text-only invocation (no tools): no coding block prepended.
        assert provider.calls[0]["system_prompt"] == "You are a test bot."


class TestCodingSystemPrompt:
    """Stage 2 — the native brain's coding-guidance system prompt."""

    def _run(self, tmp_path, req):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        _brain(provider).execute(req)
        return provider.calls[0]["system_prompt"]

    def test_tool_bearing_task_gets_coding_block(self, tmp_path):
        sp = self._run(tmp_path, _req("do a thing", tmp_path, tools=["Read", "Edit"]))
        assert "coding agent" in sp
        assert "Read a file before editing" in sp
        assert "edits[]" in sp

    def test_text_only_task_has_empty_prompt(self, tmp_path):
        sp = self._run(tmp_path, _req("summarize", tmp_path, tools=[]))
        assert sp == ""

    def test_custom_prompt_appended_after_coding_block(self, tmp_path):
        sysfile = tmp_path / "sys.md"
        sysfile.write_text("Operator override.")
        req = _req("do a thing", tmp_path, tools=["Read"])
        req.custom_system_prompt_path = sysfile
        sp = self._run(tmp_path, req)
        assert "coding agent" in sp
        assert sp.rstrip().endswith("Operator override.")
        # Coding block comes first, custom prompt after.
        assert sp.index("coding agent") < sp.index("Operator override.")


class TestComposedSystemPrompt:
    """The executor's composed standing instructions, as a system message.

    `AgentContext.system_prompt` lives outside `ctx.messages`, so compaction
    never reaches it — which is the whole point: index 0 of `messages` used to
    hold Istota's identity, rules, tool descriptions and skill inventory, and
    the first compaction replaced them with a model-written summary
    (ISSUE-375).

    The composed part is *not* gated on `allowed_tools`: an empty tool list
    suppresses `CODING_SYSTEM_PROMPT` alone. A direct text-only caller (the
    sleep cycle, health OCR) is unchanged because it supplies no composed path.

    Ordering is built-in, composed, then operator, which preserves the operator
    file's existing final-override position on this backend.
    """

    def _run(self, tmp_path, req):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        result = _brain(provider).execute(req)
        return result, provider

    def _composed(self, tmp_path, text="ISTOTA-COMPOSED-SENTINEL"):
        p = tmp_path / "task_4471_system_prompt.txt"
        p.write_text(text)
        return p

    def test_composed_follows_the_coding_block(self, tmp_path):
        composed = self._composed(tmp_path)
        req = _req("do a thing", tmp_path, tools=["Read"])
        req.composed_system_prompt_path = composed
        _, provider = self._run(tmp_path, req)
        sp = provider.calls[0]["system_prompt"]
        assert "coding agent" in sp
        assert "ISTOTA-COMPOSED-SENTINEL" in sp
        assert sp.index("coding agent") < sp.index("ISTOTA-COMPOSED-SENTINEL")

    def test_the_operator_file_still_comes_last(self, tmp_path):
        composed = self._composed(tmp_path)
        custom = tmp_path / "sys.md"
        custom.write_text("Operator override.")
        req = _req("do a thing", tmp_path, tools=["Read"])
        req.composed_system_prompt_path = composed
        req.custom_system_prompt_path = custom
        _, provider = self._run(tmp_path, req)
        sp = provider.calls[0]["system_prompt"]
        assert sp.index("coding agent") < sp.index("ISTOTA-COMPOSED-SENTINEL")
        assert sp.index("ISTOTA-COMPOSED-SENTINEL") < sp.index("Operator override.")
        assert sp.rstrip().endswith("Operator override.")

    def test_a_tool_less_task_still_gets_the_composed_block(self, tmp_path):
        """`allowed_tools=[]` drops only the coding block."""
        composed = self._composed(tmp_path)
        req = _req("summarize", tmp_path, tools=[])
        req.composed_system_prompt_path = composed
        _, provider = self._run(tmp_path, req)
        assert provider.calls[0]["system_prompt"] == "ISTOTA-COMPOSED-SENTINEL"

    def test_a_direct_text_only_call_is_unchanged(self, tmp_path):
        """The control: no composed path, so nothing new appears."""
        _, provider = self._run(tmp_path, _req("summarize", tmp_path, tools=[]))
        assert provider.calls[0]["system_prompt"] == ""

    def test_the_composed_text_is_not_in_the_user_message(self, tmp_path):
        """`req.prompt` is the user half and stays the initial user message.

        Asserted as a *pairing* — present in the system prompt, absent from
        `messages` — rather than as an absence alone. An absence alone is
        vacuous here and was measured to be: with the composed part removed
        from `_system_prompt_parts` the file is never read, so "not in the user
        message" holds for the wrong reason and the test stays green through
        the exact regression it names.
        """
        composed = self._composed(tmp_path)
        req = _req("REQUEST-SENTINEL", tmp_path, tools=["Read"])
        req.composed_system_prompt_path = composed
        _, provider = self._run(tmp_path, req)
        rendered = str(provider.calls[0]["messages"])
        assert "ISTOTA-COMPOSED-SENTINEL" in provider.calls[0]["system_prompt"]
        assert "ISTOTA-COMPOSED-SENTINEL" not in rendered
        assert "REQUEST-SENTINEL" in rendered
        assert "REQUEST-SENTINEL" not in provider.calls[0]["system_prompt"]

    def test_a_missing_composed_file_fails_the_attempt(self, tmp_path):
        """Required input. Silent omission would recreate ISSUE-375 under a
        filesystem race or a cleanup bug, so the read is unguarded and the
        brain's existing catch-all turns it into a failed result rather than a
        crashed worker."""
        req = _req("do a thing", tmp_path, tools=["Read"])
        req.composed_system_prompt_path = tmp_path / "never-written.txt"
        result, provider = self._run(tmp_path, req)
        assert result.success is False
        assert result.stop_reason == "error"
        assert provider.calls == []

    def test_the_composed_file_is_read_once_per_attempt(self, tmp_path):
        """Two consumers, one walk.

        The system text and the `system_prompt_source` label used to be derived
        by two independent walks, and the walk now opens a file. That is two
        chances to fail where one will do, and the second is the worse of them:
        by then the prompt is assembled and the run is viable, so a file that
        vanished in between would fail the attempt from a function whose only
        job is to name what the first read already got.
        """
        composed = self._composed(tmp_path)
        reads = []
        real_read = Path.read_text

        def _counting_read(self, *a, **kw):
            if self == composed:
                reads.append(self)
            return real_read(self, *a, **kw)

        req = _req("do a thing", tmp_path, tools=["Read"])
        req.composed_system_prompt_path = composed
        with patch.object(Path, "read_text", _counting_read):
            result, _ = self._run(tmp_path, req)

        assert result.success is True
        assert len(reads) == 1, f"composed file read {len(reads)} times"

    def test_a_missing_operator_file_is_still_tolerated(self, tmp_path):
        """The control for the case above: the optional file keeps its
        `exists()` gate, so an enabled-but-absent operator prompt is still an
        omission rather than a new task failure."""
        composed = self._composed(tmp_path)
        req = _req("do a thing", tmp_path, tools=["Read"])
        req.composed_system_prompt_path = composed
        req.custom_system_prompt_path = tmp_path / "absent.md"
        result, provider = self._run(tmp_path, req)
        assert result.success is True
        assert "ISTOTA-COMPOSED-SENTINEL" in provider.calls[0]["system_prompt"]


class TestModelUsed:
    def test_reports_requested_model(self, tmp_path):
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="ok")],
                    usage=Usage(input_tokens=10, output_tokens=2),
                    stop_reason="end_turn",
                )
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.model_used == "claude-sonnet-4-6"

    def test_falls_back_to_config_model_when_request_empty(self, tmp_path):
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="ok")],
                    stop_reason="end_turn",
                )
            ]
        )
        req = _req("hi", tmp_path)
        req.model = ""  # no per-task model → brain falls back to its config model
        result = _brain(provider).execute(req)
        assert result.model_used == "claude-sonnet-4-6"


class TestAdvisorIgnored:
    """advisor-model spec: the advisor tool is an Anthropic Messages beta tool
    with no wire over openai_compat. NativeBrain reads req.model/req.effort
    only — BrainRequest.advisor is present (BrainRequest is shared across
    brains) but never consulted, so setting it changes nothing."""

    def test_advisor_set_does_not_affect_result(self, tmp_path):
        def _run(advisor):
            provider = MockProvider(
                [
                    AssistantMessage(
                        content=[TextContent(text="ok")],
                        usage=Usage(input_tokens=10, output_tokens=2),
                        stop_reason="end_turn",
                    )
                ]
            )
            req = _req("hi", tmp_path)
            req.advisor = advisor
            return _brain(provider).execute(req)

        without = _run("")
        with_advisor = _run("claude-opus-5")
        assert with_advisor.success == without.success
        assert with_advisor.result_text == without.result_text
        assert with_advisor.model_used == without.model_used


class TestToolUse:
    def test_write_tool_then_completion(self, tmp_path):
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[
                        ToolCallContent(
                            id="c1",
                            name="Write",
                            arguments={"file_path": "out.txt", "content": "hi"},
                        )
                    ],
                    stop_reason="tool_use",
                ),
                AssistantMessage(
                    content=[TextContent(text="Wrote the file.")],
                    stop_reason="end_turn",
                ),
            ]
        )
        req = _req("write a file", tmp_path, tools=["Write", "Read"])
        result = _brain(provider).execute(req)
        assert result.success is True
        assert result.result_text == "Wrote the file."
        assert (tmp_path / "out.txt").read_text() == "hi"

    def test_trace_and_actions(self, tmp_path):
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[
                        ToolCallContent(
                            id="c1",
                            name="Write",
                            arguments={"file_path": "out.txt", "content": "hi"},
                        )
                    ],
                    stop_reason="tool_use",
                ),
                AssistantMessage(
                    content=[TextContent(text="Done.")], stop_reason="end_turn"
                ),
            ]
        )
        req = _req("write", tmp_path, tools=["Write"])
        result = _brain(provider).execute(req)
        trace = json.loads(result.execution_trace)
        assert any(e["type"] == "tool" for e in trace)
        assert any(e["type"] == "text" for e in trace)
        actions = json.loads(result.actions_taken)
        assert any("out.txt" in a for a in actions)

    def test_only_allowed_tools_exposed(self, tmp_path):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        req = _req("hi", tmp_path, tools=["Read"])
        _brain(provider).execute(req)
        tool_names = {t.name for t in provider.calls[0]["tools"]}
        assert tool_names == {"Read"}


class TestArgumentsThatAreNotAnObject:
    """ISSUE-1163: a call whose arguments decode to a string, null or a list
    gives the model an error result; it must not end the attempt."""

    class _RecordingServer:
        failure = None
        tools: list[str] = []

        def __init__(self):
            self.calls = []

        async def aclose(self):
            return None

        async def call(self, name, call_id, args, on_update, abort):
            from istota.agent.tools import ToolResult

            self.calls.append((name, args))
            return ToolResult(content=[TextContent(text="ok")])

    class _SseProvider:
        """Turn 1 goes through openai_compat's real SSE parser; turn 2 is text."""

        def __init__(self, args_text, tool):
            from istota.llm.openai_compat import OpenAICompatibleProvider

            self.parser = OpenAICompatibleProvider(api_key="k", base_url="http://x")
            chunk = {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_1", "type": "function",
                "function": {"name": tool, "arguments": args_text},
            }]}, "finish_reason": None}]}
            end = {"choices": [{"delta": {}, "finish_reason": "tool_calls"}],
                   "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
            self.lines = [f"data: {json.dumps(chunk)}", f"data: {json.dumps(end)}", "data: [DONE]"]
            self.requests = []

        async def stream(self, system_prompt, messages, tools, *, model="", **kw):
            self.requests.append(list(messages))
            if len(self.requests) == 1:
                async def _lines():
                    for line in self.lines:
                        yield line

                async for ev in self.parser._parse_sse_lines(_lines(), model):
                    yield ev
                return
            yield StreamDone(message=AssistantMessage(
                content=[TextContent(text="done")], usage=Usage(input_tokens=1, output_tokens=1)))

    @pytest.mark.parametrize("tool", ["Read", "Bash"])
    @pytest.mark.parametrize(
        "args_text",
        [
            json.dumps(json.dumps({"file_path": "a.txt", "command": "ls"})),
            "null",
            '["a.txt"]',
        ],
        ids=["double-encoded", "null", "list"],
    )
    def test_the_model_gets_an_error_result(self, tmp_path, monkeypatch, tool, args_text):
        server = self._RecordingServer()

        async def _fake_start(self, req, abort):
            return server

        monkeypatch.setattr(NativeBrain, "_start_tool_server", _fake_start)
        provider = self._SseProvider(args_text, tool)
        req = _req("hi", tmp_path, tools=["Read", "Grep", "Bash"])
        result = _brain(provider).execute(req)

        assert result.success, result.result_text
        assert result.result_text == "done"
        assert server.calls == []
        results = [m for m in provider.requests[1] if isinstance(m, ToolResultMessage)]
        assert len(results) == 1
        assert results[0].is_error
        assert results[0].content[0].text == f"{tool}: arguments must be an object"

    def _run(self, tmp_path, monkeypatch, args_text, tool):
        server = self._RecordingServer()

        async def _fake_start(self, req, abort):
            return server

        monkeypatch.setattr(NativeBrain, "_start_tool_server", _fake_start)
        provider = self._SseProvider(args_text, tool)
        req = _req("hi", tmp_path, tools=["Read", "Write", "Grep", "Bash"])
        result = _brain(provider).execute(req)
        results = [m for m in provider.requests[-1] if isinstance(m, ToolResultMessage)]
        return result, server, results

    def test_invalid_json_is_reported_not_run(self, tmp_path, monkeypatch):
        result, server, results = self._run(tmp_path, monkeypatch, '{"file_path": ', "Read")
        assert result.success, result.result_text
        assert server.calls == []
        assert results[0].content[0].text == "Read: arguments are not valid JSON"

    def test_deeply_nested_json_is_reported_not_run(self, tmp_path, monkeypatch):
        args_text = '{"x": ' + "[" * 20_000 + "]" * 20_000 + "}"
        result, server, results = self._run(tmp_path, monkeypatch, args_text, "Read")
        assert result.success, result.result_text
        assert server.calls == []
        assert results[0].content[0].text == "Read: arguments are not valid JSON"

    @pytest.mark.parametrize(
        "tool,args_text",
        [
            ("Read", '{"file_path": ["a.txt"]}'),
            ("Write", '{"file_path": ["a.txt"], "content": "x"}'),
            ("Read", '{"file_path": {"p": "a.txt"}}'),
            ("Bash", '{"command": 5}'),
        ],
    )
    def test_a_path_or_command_of_the_wrong_type_does_not_end_the_attempt(
        self, tmp_path, monkeypatch, tool, args_text
    ):
        # The progress label and the parallel-batch overlap check read the
        # arguments as sent, before preparation; a list path used to raise there.
        result, _server, results = self._run(tmp_path, monkeypatch, args_text, tool)
        assert result.success, result.result_text
        assert len(results) == 1


class TestProviderLifecycle:
    """NB-17: a self-built provider's HTTP client is closed per task; an
    injected provider is left alone (the caller owns it)."""

    def test_injected_provider_not_closed(self, tmp_path):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="ok")], stop_reason="end_turn")]
        )
        brain = _brain(provider)
        assert brain._owns_provider is False
        brain.execute(_req("hi", tmp_path))  # must not raise / close the mock

    def test_self_built_provider_is_closed(self, tmp_path):
        closed = {"v": False}

        class _Prov:
            async def stream(self, *a, **k):
                from istota.llm.provider import StreamDone

                yield StreamDone(
                    message=AssistantMessage(
                        content=[TextContent(text="ok")], stop_reason="end_turn"
                    )
                )

            async def aclose(self):
                closed["v"] = True

        brain = _brain(MockProvider([]))
        # Simulate a self-built provider.
        brain._provider = _Prov()
        brain._owns_provider = True
        brain.execute(_req("hi", tmp_path))
        assert closed["v"] is True


class TestFsConfinement:
    """NB-1: the request's roots reach the tools that enforce them.

    The tools moved into `istota.sandbox.tool_server`, so the seam under test moved
    with them: `BrainRequest` → `NativeBrain._hello_payload` → the `hello`
    frame → `tool_server.build_env` → `ToolEnv`. These drive that translation
    directly rather than through a subprocess, which keeps the file fast and
    keeps the assertion on the plumbing; `tests/test_tool_server.py` runs the
    same refusals through a real server over a real socket, and
    `tests/linux/test_tool_server_real.py` is where an outside path is asserted
    *absent* rather than refused.
    """

    def _tool(self, brain, req, name):
        from istota.session.tools import build_default_tools
        from istota.sandbox.tool_server import build_env

        env = build_env(brain._hello_payload(req))
        return next(t for t in build_default_tools(env) if t.schema.name == name)

    def test_roots_confine_read_tool(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "in.txt").write_text("inside\n")
        secret = tmp_path / "secret.txt"
        secret.write_text("classified\n")

        req = _req("hi", tmp_path, tools=["Read"])
        req.fs_read_roots = [ws]
        req.fs_write_roots = [ws]
        read = self._tool(_brain(MockProvider([])), req, "Read")

        ok = asyncio.run(read.execute("c", {"file_path": str(ws / "in.txt")}, None, None))
        assert "inside" in ok.content[0].text
        blocked = asyncio.run(read.execute("c", {"file_path": str(secret)}, None, None))
        assert "classified" not in blocked.content[0].text
        assert "workspace" in blocked.content[0].text.lower()

    def test_write_denied_roots_thread_through_to_the_tools(self, tmp_path):
        """Dropping either plumbing line leaves the ToolEnv-level tests green,
        so this is where the carve-out is proven to arrive."""
        ws = tmp_path / "ws"
        carve = ws / ".developer"
        carve.mkdir(parents=True)
        (carve / "credential-fetch").write_text("original\n")

        req = _req("hi", tmp_path, tools=["Write"])
        req.fs_read_roots = [ws]
        req.fs_write_roots = [ws]
        req.fs_write_denied_roots = [carve]
        write = self._tool(_brain(MockProvider([])), req, "Write")

        blocked = asyncio.run(write.execute(
            "c", {"file_path": str(carve / "credential-fetch"), "content": "x"}, None, None,
        ))
        assert (carve / "credential-fetch").read_text() == "original\n"
        assert "read-only" in blocked.content[0].text.lower()

        ok = asyncio.run(write.execute(
            "c", {"file_path": str(ws / "notes.txt"), "content": "fine\n"}, None, None,
        ))
        assert (ws / "notes.txt").read_text() == "fine\n"
        assert "Created" in ok.content[0].text

    def test_no_roots_means_unconfined(self, tmp_path):
        secret = tmp_path / "secret.txt"
        secret.write_text("readable\n")
        req = _req("hi", tmp_path, tools=["Read"])  # no fs roots
        read = self._tool(_brain(MockProvider([])), req, "Read")
        out = asyncio.run(read.execute("c", {"file_path": str(secret)}, None, None))
        assert "readable" in out.content[0].text

    def test_relative_paths_resolve_under_write_root(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        req = _req("hi", tmp_path, tools=["Write"])
        req.fs_read_roots = [ws]
        req.fs_write_roots = [ws]
        write = self._tool(_brain(MockProvider([])), req, "Write")
        asyncio.run(write.execute("c", {"file_path": "rel.txt", "content": "x"}, None, None))
        assert (ws / "rel.txt").read_text() == "x"

    def test_none_means_none_rather_than_an_empty_allowlist(self, tmp_path):
        """The one translation with two plausible spellings and only one right
        answer. `read_roots=None` is *unconfined*; `read_roots=()` refuses
        every path. JSON has no tuple, so both would arrive as a list unless
        `None` is carried as `null` — and an unconfined dev machine that
        started refusing every read would look like a broken tool rather than
        like a bad translation."""
        from istota.sandbox.tool_server import build_env

        brain = _brain(MockProvider([]))
        unconfined = build_env(brain._hello_payload(_req("hi", tmp_path, tools=["Read"])))
        assert unconfined.read_roots is None and unconfined.confined is False

        req = _req("hi", tmp_path, tools=["Read"])
        req.fs_read_roots = [tmp_path]
        req.fs_write_roots = [tmp_path]
        confined = build_env(brain._hello_payload(req))
        assert confined.read_roots == (tmp_path,) and confined.confined is True


class TestADeadToolServerFailsTheAttempt:
    """Which of two terminal states a broken sandbox produces, and which a
    stopped task produces, when the two are indistinguishable from the socket.

    A dead tool server sets the loop's abort, and the loop reports an abort as
    `aborted`, which `_build_result` turns into "Cancelled by user" — a
    success-shaped state the scheduler neither retries nor reports. So the
    failure check has to outrank it. But `!stop` and the web cancel endpoint
    *kill the recorded worker_pid's process group*, which is now the tool
    server, so a genuine cancellation also produces a dead server — and there
    the cancellation has to outrank the failure back. Both orderings are here
    because each is the other's control.

    A stand-in server rather than a killed one: what is under test is the
    ordering in `_execute_async`, and `tests/test_tool_server.py` is where a
    real process is killed and the recorded text is checked.
    """

    class _DeadServer:
        failure = "the tool server exited (exit 2)"
        tools: list[str] = []

        async def aclose(self):
            return None

        async def call(self, *a, **kw):  # pragma: no cover - never reached
            raise AssertionError("the model in this test calls no tool")

    def _run(self, tmp_path, monkeypatch, cancelled: bool):
        async def _fake_start(self, req, abort):
            return TestADeadToolServerFailsTheAttempt._DeadServer()

        monkeypatch.setattr(NativeBrain, "_start_tool_server", _fake_start)
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="done")], stop_reason="end_turn")]
        )
        req = _req("hi", tmp_path, tools=["Bash"])
        req.cancel_check = (lambda: cancelled)
        return _brain(provider).execute(req)

    def test_a_broken_sandbox_fails_the_attempt(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, cancelled=False)

        assert result.success is False
        assert result.stop_reason == "error"
        assert "tool server" in result.result_text
        # Not the cancel wording, which the scheduler matches by exact equality
        # and neither retries nor reports.
        assert result.result_text != "Cancelled by user"

    def test_a_stopped_task_still_reports_as_cancelled(self, tmp_path, monkeypatch):
        """`!stop` kills the group the recorded pid leads, so the server dies
        *because* the user stopped the task. Reporting that as a failed attempt
        would put the task the user just stopped back on the retry ladder."""
        result = self._run(tmp_path, monkeypatch, cancelled=True)

        assert result.stop_reason == "cancelled"
        assert result.result_text == "Cancelled by user"


class TestErrorAndStops:
    def test_error_stop(self, tmp_path):
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="")],
                    stop_reason="error",
                    error_message="HTTP 400: bad",
                )
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is False
        assert result.stop_reason == "error"

    def test_max_turns_stops(self, tmp_path):
        # Model keeps calling a tool forever; max_turns caps it.
        turns = [
            AssistantMessage(
                content=[
                    ToolCallContent(
                        id=f"c{i}", name="Read", arguments={"file_path": "README"}
                    )
                ],
                stop_reason="tool_use",
            )
            for i in range(20)
        ]
        provider = MockProvider(turns)
        req = _req("loop", tmp_path, tools=["Read"])
        result = _brain(provider, max_turns=3).execute(req)
        # A capped run surfaces its real stop_reason ("max_turns") rather than
        # being masked as "completed" — so a truncated-by-cap task stays visible
        # to stop_reason-keyed dispatch and the done event instead of reading as
        # a natural completion.
        assert result.stop_reason == "max_turns"
        # …with an informative marker rather than an empty success.
        assert "maximum number of steps" in result.result_text
        # Only ran up to the cap, not all 20 scripted turns.
        assert len(provider.calls) <= 4

    @pytest.mark.parametrize("configured, requested, expected_calls", [(10, 2, 2), (2, 10, 2)])
    def test_a_request_turn_cap_lowers_the_configured_one_and_never_raises_it(
        self, tmp_path, configured, requested, expected_calls,
    ):
        """An assignment wake's `per_wake_turns` (`BrainRequest.max_turns`):
        the run stops at the lower of the two caps."""
        turns = [
            AssistantMessage(
                content=[ToolCallContent(id=f"c{i}", name="Read", arguments={"file_path": "README"})],
                stop_reason="tool_use",
            )
            for i in range(20)
        ]
        provider = MockProvider(turns)
        req = _req("loop", tmp_path, tools=["Read"])
        req.max_turns = requested
        result = _brain(provider, max_turns=configured).execute(req)
        assert result.stop_reason == "max_turns"
        assert len(provider.calls) == expected_calls

    def test_max_turns_keeps_the_narration_it_was_capped_mid(self, tmp_path):
        """ISSUE-187 defects 1-2 must survive the ISSUE-211 final-turn rule.

        A cap lands on whatever turn the model was on, routinely a tool-only
        one. The marker labels the text as incomplete, so delivering the last
        thing the model said alongside it is honest — dropping it would leave
        the user a bare "reached the maximum number of steps".
        """
        turns = [
            AssistantMessage(
                content=[
                    TextContent(text="Let me move to Otodom and OLX next."),
                    ToolCallContent(
                        id="c0", name="Read", arguments={"file_path": "README"}
                    ),
                ],
                stop_reason="tool_use",
            ),
        ] + [
            AssistantMessage(
                content=[
                    ToolCallContent(
                        id=f"c{i}", name="Read", arguments={"file_path": "README"}
                    )
                ],
                stop_reason="tool_use",
            )
            for i in range(1, 20)
        ]
        result = _brain(MockProvider(turns), max_turns=2).execute(
            _req("search", tmp_path, tools=["Read"])
        )
        assert result.stop_reason == "max_turns"
        assert "Let me move to Otodom and OLX next." in result.result_text
        assert "maximum number of steps" in result.result_text

    def test_cancellation(self, tmp_path):
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="first")], stop_reason="end_turn"
                ),
            ]
        )

        cancelled = {"v": False}

        def cancel_check():
            return cancelled["v"]

        req = _req("hi", tmp_path)
        req.cancel_check = cancel_check
        cancelled["v"] = True  # cancelled before the run starts
        result = _brain(provider).execute(req)
        assert result.stop_reason == "cancelled"
        assert result.success is False

    def test_cancellation_emits_scheduler_magic_string(self, tmp_path):
        # The executor drops stop_reason; the scheduler routes cancellation by
        # matching result_text == "Cancelled by user" exactly. NativeBrain must
        # emit that string or a cancelled task gets retried.
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="x")], stop_reason="end_turn")]
        )
        req = _req("hi", tmp_path)
        req.cancel_check = lambda: True
        result = _brain(provider).execute(req)
        assert result.result_text == "Cancelled by user"

    def test_cancel_poll_runs_off_the_event_loop(self, tmp_path):
        # NB-9: cancel_check is a synchronous DB read; the poller must run it via
        # asyncio.to_thread so SQLite lock contention can't freeze the loop.
        import contextlib
        import threading

        seen = {}

        async def _drive():
            loop_thread = threading.get_ident()

            def check():
                seen["thread"] = threading.get_ident()
                seen["loop_thread"] = loop_thread
                return False

            abort = asyncio.Event()
            task = asyncio.create_task(NativeBrain._poll_cancel(check, abort))
            await asyncio.sleep(0.1)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        asyncio.run(_drive())
        assert seen.get("thread") is not None
        assert seen["thread"] != seen["loop_thread"]

    def test_error_surfaces_message_into_result_text(self, tmp_path):
        # The scheduler classifies policy refusals / errors from result_text; an
        # empty string reads as a generic failure. The provider's error_message
        # must reach result_text.
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="")],
                    stop_reason="error",
                    error_message="API Error: 400 content policy refused",
                )
            ]
        )
        result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is False
        assert result.stop_reason == "error"
        assert "content policy refused" in result.result_text

    def test_cancel_check_exception_does_not_crash_run(self, tmp_path):
        # A transient cancel_check failure (e.g. SQLite lock) must not abort the
        # run or crash the brain — it's treated as "not cancelled".
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="done")], stop_reason="end_turn")]
        )

        def boom():
            raise RuntimeError("db locked")

        req = _req("hi", tmp_path)
        req.cancel_check = boom
        result = _brain(provider).execute(req)
        assert result.success is True
        assert result.result_text == "done"


class TestLiveCancellation:
    class _BlockedProvider:
        """A provider waiting for its first byte, as a slow HTTP stream does."""

        def __init__(self):
            self.started = threading.Event()
            self._loop = None
            self._release = None

        async def stream(self, *args, **kwargs):
            self._loop = asyncio.get_running_loop()
            self._release = asyncio.Event()
            self.started.set()
            await self._release.wait()
            if False:
                yield StreamStart()

        def release(self):
            if self._loop is not None and self._release is not None:
                self._loop.call_soon_threadsafe(self._release.set)

    def test_cancel_interrupts_provider_wait_before_first_event(self, tmp_path):
        provider = self._BlockedProvider()
        cancelled = threading.Event()
        req = _req("wait forever", tmp_path)
        req.cancel_check = cancelled.is_set

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_brain(provider).execute, req)
            assert provider.started.wait(timeout=1)
            cancelled.set()
            try:
                result = future.result(timeout=2)
            except FutureTimeoutError:
                provider.release()
                future.result(timeout=1)
                raise

        assert result.stop_reason == "cancelled"
        assert result.result_text == "Cancelled by user"

    @pytest.mark.parametrize("control", ["command", "web"])
    def test_chat_cancel_controls_interrupt_native_provider_wait(
        self, control, make_config, monkeypatch, tmp_path,
    ):
        from istota.commands import CommandContext, cmd_stop

        config = make_config()
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(
                conn,
                prompt="wait forever",
                user_id="alice",
                source_type="web" if control == "web" else "talk",
                conversation_token="room1",
            )
            db.update_task_status(conn, task_id, "running")

        provider = self._BlockedProvider()
        req = _req("wait forever", tmp_path)

        def cancelled():
            with db.get_db(config.db_path) as conn:
                return db.is_task_cancelled(conn, task_id)

        req.cancel_check = cancelled
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_brain(provider).execute, req)
            assert provider.started.wait(timeout=1)

            if control == "command":
                with db.get_db(config.db_path) as conn:
                    asyncio.run(cmd_stop(CommandContext(
                        config=config,
                        conn=conn,
                        user_id="alice",
                        conversation_token="room1",
                        args="",
                    )))
            else:
                import istota.webui.app as web_app

                monkeypatch.setattr(web_app, "_config", config)
                web_app._chat_cancel_task(task_id, "alice")

            try:
                result = future.result(timeout=2)
            except FutureTimeoutError:
                provider.release()
                future.result(timeout=1)
                raise

        assert result.stop_reason == "cancelled"
        assert result.result_text == "Cancelled by user"


class TestProgressStreaming:
    """ISSUE-111: in-progress updates must reach the on_progress sink.

    The scheduler's Talk-edit callback calls ``asyncio.run()`` internally. The
    native brain drives ``on_progress`` from inside its own ``asyncio.run`` event
    loop, so calling the callback directly would invoke ``asyncio.run()`` from a
    running loop → RuntimeError, silently dropping every update. The brain must
    invoke the sync callback off the loop so its ``asyncio.run`` works.
    """

    def _scheduler_like_callback(self, log):
        """Mimic the scheduler progress callback: it calls asyncio.run()."""

        def callback(event):
            log.append(("received", type(event).__name__))

            async def _edit():
                return True

            asyncio.run(_edit())  # exactly what edit_talk_message does
            log.append(("edited", type(event).__name__))

        return callback

    def test_tool_and_text_progress_reach_sink(self, tmp_path):
        provider = MockProvider(
            [
                # Turn 1: intermediate text + a tool call.
                AssistantMessage(
                    content=[
                        TextContent(text="Working on it."),
                        ToolCallContent(
                            id="c1",
                            name="Write",
                            arguments={"file_path": "out.txt", "content": "hi"},
                        ),
                    ],
                    stop_reason="tool_use",
                ),
                # Turn 2: final answer — its text becomes result_text.
                AssistantMessage(
                    content=[TextContent(text="Wrote the file.")],
                    stop_reason="end_turn",
                ),
            ]
        )
        log: list[tuple[str, str]] = []
        req = _req("write a file", tmp_path, tools=["Write"])
        req.on_progress = self._scheduler_like_callback(log)
        result = _brain(provider).execute(req)

        assert result.success is True
        assert result.result_text == "Wrote the file."
        # Each received event must also be fully processed by the callback —
        # i.e. its internal asyncio.run() completed, not swallowed as a
        # RuntimeError ("asyncio.run() cannot be called from a running loop").
        received = [name for kind, name in log if kind == "received"]
        edited = [name for kind, name in log if kind == "edited"]
        assert "ToolUseEvent" in received
        assert "ToolEndEvent" in received  # NativeBrain emits tool completion
        # "Working on it." and "Wrote the file." both stream as TextDeltaEvents
        # (token-level answer streaming). The brain also flushes intermediate-turn
        # text as a whole-turn TextEvent so push surfaces (Talk) still get
        # narration — here turn 1's "Working on it." Only the *final* turn's
        # TextEvent is suppressed (its text becomes result_text); the executor
        # dedupes deltas-vs-TextEvent per surface downstream.
        assert "TextDeltaEvent" in received
        assert "TextEvent" in received
        assert edited == received  # every callback ran to completion

    def test_streaming_suppresses_whole_turn_text_event(self, tmp_path):
        # With delta streaming the answer arrives incrementally as
        # TextDeltaEvents; the whole-turn TextEvent flush must be suppressed so a
        # stream surface doesn't render the answer twice. result_text is intact.
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="The answer is 42.")],
                    stop_reason="end_turn",
                ),
            ]
        )
        log: list[tuple[str, str]] = []
        req = _req("question", tmp_path)
        req.on_progress = self._scheduler_like_callback(log)
        result = _brain(provider).execute(req)

        assert result.success is True
        assert result.result_text == "The answer is 42."
        received = [name for kind, name in log if kind == "received"]
        assert "TextDeltaEvent" in received  # answer streamed as deltas
        assert "TextEvent" not in received   # whole-turn flush suppressed

    def test_progress_callback_exception_does_not_crash_run(self, tmp_path):
        provider = MockProvider(
            [AssistantMessage(content=[TextContent(text="done")], stop_reason="end_turn")]
        )

        def boom(event):
            raise RuntimeError("talk server down")

        req = _req("hi", tmp_path)
        req.on_progress = boom
        result = _brain(provider).execute(req)
        assert result.success is True
        assert result.result_text == "done"


class TestAnswerStreaming:
    """Stage 3 — provider TextDeltas are forwarded as ordered TextDeltaEvents."""

    def test_text_deltas_forwarded_in_order(self, tmp_path):
        from istota.brain import TextDeltaEvent, TextEvent

        class _DeltaProvider:
            async def stream(
                self, system_prompt, messages, tools, *, model="", max_tokens=16384, **kw
            ) -> AsyncIterator:
                yield StreamStart()
                for frag in ["Hel", "lo, ", "world"]:
                    yield TextDelta(text=frag)
                yield StreamDone(
                    message=AssistantMessage(
                        content=[TextContent(text="Hello, world")],
                        stop_reason="end_turn",
                    )
                )

        captured: list = []
        req = _req("hi", tmp_path)
        req.on_progress = lambda ev: captured.append(ev)
        result = _brain(_DeltaProvider()).execute(req)

        deltas = [e.text for e in captured if isinstance(e, TextDeltaEvent)]
        assert deltas == ["Hel", "lo, ", "world"]  # forwarded in arrival order
        # No whole-turn TextEvent — the deltas carried it (no double-render).
        assert not any(isinstance(e, TextEvent) for e in captured)
        # The canonical result still equals the assembled final-turn text.
        assert result.result_text == "Hello, world"


class TestThinkingStreaming:
    """Stage 4 — provider reasoning deltas surface as ThinkingDeltaEvents and stay
    out of result_text."""

    def test_thinking_deltas_forwarded_and_excluded_from_result(self, tmp_path):
        from istota.brain import TextDeltaEvent, ThinkingDeltaEvent

        class _ThinkingProvider:
            async def stream(
                self, system_prompt, messages, tools, *, model="", max_tokens=16384, **kw
            ) -> AsyncIterator:
                yield StreamStart()
                # Reasoning streams first (Anthropic-compat reasoning_content),
                # then the answer content.
                for frag in ["Let me ", "think… "]:
                    yield ThinkingDelta(thinking=frag)
                for frag in ["The ", "answer."]:
                    yield TextDelta(text=frag)
                yield StreamDone(
                    message=AssistantMessage(
                        content=[TextContent(text="The answer.")],
                        stop_reason="end_turn",
                    )
                )

        captured: list = []
        req = _req("hi", tmp_path)
        req.on_progress = lambda ev: captured.append(ev)
        result = _brain(_ThinkingProvider()).execute(req)

        thinking = [e.thinking for e in captured if isinstance(e, ThinkingDeltaEvent)]
        assert thinking == ["Let me ", "think… "]
        # Reasoning never lands in the answer stream or the canonical result.
        deltas = [e.text for e in captured if isinstance(e, TextDeltaEvent)]
        assert deltas == ["The ", "answer."]
        assert result.result_text == "The answer."
        assert "Let me" not in result.result_text


class TestFinalTurnIsTheAnswer:
    """ISSUE-211 — the durable answer is the *final* turn's text, never an
    earlier turn's between-tool-calls narration."""

    def test_empty_final_turn_does_not_promote_earlier_narration(self, tmp_path):
        provider = MockProvider(
            [
                # Turn 1: narration, then a tool call — mid-flight by construction.
                AssistantMessage(
                    content=[
                        TextContent(text="Let me check the calendar."),
                        ToolCallContent(
                            id="c1",
                            name="Write",
                            arguments={"file_path": "out.txt", "content": "hi"},
                        ),
                    ],
                    stop_reason="tool_use",
                ),
                # Turn 2: the model stops with nothing to say.
                AssistantMessage(content=[], stop_reason="end_turn"),
            ]
        )
        result = _brain(provider).execute(_req("what's on today", tmp_path, tools=["Write"]))
        assert result.success is True
        assert "Let me check the calendar." not in result.result_text
        assert result.result_text.strip() == ""

    def test_orphaned_narration_still_reaches_progress(self, tmp_path):
        """The held block is no longer the answer, so it must be released as a
        progress event rather than suppressed into nothing."""
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[
                        TextContent(text="Let me check the calendar."),
                        ToolCallContent(
                            id="c1",
                            name="Write",
                            arguments={"file_path": "out.txt", "content": "hi"},
                        ),
                    ],
                    stop_reason="tool_use",
                ),
                AssistantMessage(content=[], stop_reason="end_turn"),
            ]
        )
        captured: list = []
        req = _req("what's on today", tmp_path, tools=["Write"])
        req.on_progress = lambda ev: captured.append(ev)
        _brain(provider).execute(req)
        # Must be the whole-turn TextEvent, not the TextDeltaEvent that streams
        # regardless — asserting on `.text` alone would pass with the release
        # branch deleted, since both event types carry that attribute.
        assert any(
            isinstance(e, TextEvent) and e.text == "Let me check the calendar."
            for e in captured
        )

    def test_trace_keeps_document_order_through_composition(self, tmp_path):
        """End-to-end: the brain's own trace, composed the way the executor
        composes it, must not hand back narration.

        The agent loop executes a turn's tools before emitting its turn_end, so
        appending tool entries as they fire recorded them *ahead* of the text
        the model wrote first. The finality rule reads "text after the last tool
        call" as the final message, so an inverted trace made narration look
        like the answer. Asserting only at the brain boundary misses this.
        """
        from istota.session.result import _compose_full_result

        provider = MockProvider(
            [
                AssistantMessage(
                    content=[
                        TextContent(text="Let me check the calendar. " * 30),
                        ToolCallContent(
                            id="c1",
                            name="Write",
                            arguments={"file_path": "out.txt", "content": "hi"},
                        ),
                    ],
                    stop_reason="tool_use",
                ),
                AssistantMessage(content=[], stop_reason="end_turn"),
            ]
        )
        result = _brain(provider).execute(_req("what's on today", tmp_path, tools=["Write"]))
        trace = json.loads(result.execution_trace)
        kinds = [e["type"] for e in trace]
        assert kinds == ["text", "tool"], kinds

        class _T:
            id, source_type = 1, "talk"
            heartbeat_silent, scheduled_job_id = False, None

        composed = _compose_full_result(result.result_text, trace, task=_T())
        assert not composed.startswith("Let me check the calendar.")
        assert "without a final response" in composed

    def test_final_turn_text_still_wins_normally(self, tmp_path):
        provider = MockProvider(
            [
                AssistantMessage(
                    content=[
                        TextContent(text="Let me check the calendar."),
                        ToolCallContent(
                            id="c1",
                            name="Write",
                            arguments={"file_path": "out.txt", "content": "hi"},
                        ),
                    ],
                    stop_reason="tool_use",
                ),
                AssistantMessage(
                    content=[TextContent(text="Your meeting is at 3pm.")],
                    stop_reason="end_turn",
                ),
            ]
        )
        result = _brain(provider).execute(_req("what's on today", tmp_path, tools=["Write"]))
        assert result.result_text == "Your meeting is at 3pm."


class TestTimeout:
    def test_wall_clock_timeout_aborts(self, tmp_path):
        # A provider that streams forever must be stopped at the task deadline,
        # tagged stop_reason="timeout" — not run unbounded (which would let the
        # scheduler reclaim and double-run the task).
        class _ForeverProvider:
            async def stream(
                self, system_prompt, messages, tools, *, model="", max_tokens=16384, **kw
            ) -> AsyncIterator:
                yield StreamStart()
                for _ in range(100000):
                    yield TextDelta(text="x")
                    await asyncio.sleep(0.02)

        req = _req("hang", tmp_path)
        req.timeout_seconds = 1
        result = _brain(_ForeverProvider()).execute(req)
        assert result.success is False
        assert result.stop_reason == "timeout"
        assert "timed out" in result.result_text


class TestRetryProvider:
    def test_streamstart_before_error_is_still_retried(self, tmp_path, monkeypatch):
        # _RetryingProvider must not treat StreamStart as a committed turn: a
        # transient error after StreamStart (but before any real delta) is
        # retryable. Regression for the StreamStart-commits-the-turn bug.
        from istota.brain import native as native_mod

        monkeypatch.setattr(native_mod, "_API_RETRY_BASE_DELAY", 0.0)

        calls = {"n": 0}

        class _Flaky:
            async def stream(
                self, system_prompt, messages, tools, *, model="", max_tokens=16384, **kw
            ) -> AsyncIterator:
                calls["n"] += 1
                yield StreamStart()
                if calls["n"] == 1:
                    yield StreamError(
                        message=AssistantMessage(
                            stop_reason="error", error_message="HTTP 503: overloaded"
                        )
                    )
                else:
                    yield StreamDone(
                        message=AssistantMessage(
                            content=[TextContent(text="recovered")],
                            stop_reason="end_turn",
                        )
                    )

        result = _brain(_Flaky()).execute(_req("hi", tmp_path))
        assert calls["n"] == 2  # retried despite the leading StreamStart
        assert result.success is True
        assert result.result_text == "recovered"


class TestCacheTelemetry:
    def test_hit_rate_logged_at_task_end(self, tmp_path, caplog):
        import logging

        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="done")],
                    usage=Usage(
                        input_tokens=100,
                        output_tokens=10,
                        cache_read_tokens=40,
                        cache_write_tokens=25,
                    ),
                    stop_reason="end_turn",
                )
            ]
        )
        with caplog.at_level(logging.INFO, logger="istota.brain.native"):
            _brain(provider).execute(_req("hi", tmp_path))
        line = next((r.message for r in caplog.records if "cache" in r.message), None)
        assert line is not None
        assert "hit_rate=" in line
        assert "read=40" in line
        assert "input=100" in line
        # The documented cache_creation → cache_write_tokens mapping reaches the
        # task-end footer (closes the end-to-end loop, not just the SSE parse).
        assert "write=25" in line

    def test_hit_rate_clamped_at_100(self, tmp_path, caplog):
        # A non-conforming provider can report cache reads outside prompt_tokens;
        # the footer must not show a >100% rate.
        import logging

        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="done")],
                    usage=Usage(
                        input_tokens=10, output_tokens=5, cache_read_tokens=40
                    ),
                    stop_reason="end_turn",
                )
            ]
        )
        with caplog.at_level(logging.INFO, logger="istota.brain.native"):
            _brain(provider).execute(_req("hi", tmp_path))
        line = next((r.message for r in caplog.records if "cache" in r.message), None)
        assert line is not None
        assert "hit_rate=100.0%" in line

    def test_zero_input_no_divide_by_zero(self, tmp_path, caplog):
        import logging

        provider = MockProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="done")],
                    usage=Usage(input_tokens=0, output_tokens=0),
                    stop_reason="end_turn",
                )
            ]
        )
        with caplog.at_level(logging.INFO, logger="istota.brain.native"):
            result = _brain(provider).execute(_req("hi", tmp_path))
        assert result.success is True  # did not crash on divide-by-zero
        line = next((r.message for r in caplog.records if "cache" in r.message), None)
        assert line is not None
        assert "hit_rate=0" in line


class _ScriptedHttp:
    """Stands in for the provider's httpx client: one scripted response per
    request, and every request body kept, so a test reads the real wire."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.bodies: list[dict] = []

    def stream(self, method, url, json=None, **kw):
        self.bodies.append(json)
        status, lines = self._responses.pop(0)
        return _ScriptedResponse(status, lines)

    async def aclose(self):
        pass


class _ScriptedResponse:
    def __init__(self, status, lines):
        self.status_code = status
        self._lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aread(self):
        return "\n".join(self._lines).encode()

    async def aiter_lines(self):
        for line in self._lines:
            yield line


def _sse_chunk(delta: dict, finish: str | None = None) -> str:
    return "data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]})


def _reasoned_read(call_id: str, path: Path) -> tuple[int, list[str]]:
    """A 200 turn with encrypted reasoning and one Read call, as OpenRouter
    streams it."""
    return 200, [
        _sse_chunk(
            {"reasoning_details": [{"type": "reasoning.encrypted", "data": "ZW5j", "index": 0}]}
        ),
        _sse_chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": call_id,
                        "function": {
                            "name": "Read",
                            "arguments": json.dumps({"file_path": str(path)}),
                        },
                    }
                ]
            }
        ),
        _sse_chunk({}, "tool_calls"),
        "data: [DONE]",
    ]


_TEXT_TURN = (200, [_sse_chunk({"content": "done"}), _sse_chunk({}, "stop"), "data: [DONE]"])


def _assistant_wires(body: dict) -> list[dict]:
    return [m for m in body["messages"] if m["role"] == "assistant"]


class TestReasoningRejectionReissue:
    """Stage 4: a refused reasoning replay is re-sent once without it, and
    replay stays off for the rest of the attempt."""

    def _run(self, tmp_path, responses):
        from istota.config import SessionLogConfig
        from istota.llm.openai_compat import OpenAICompatibleProvider

        notes = tmp_path / "notes.txt"
        notes.write_text("hello\n")
        http = _ScriptedHttp(
            [r(notes) if callable(r) else r for r in responses]
        )
        provider = OpenAICompatibleProvider(
            api_key="k", base_url="https://openrouter.ai/api/v1", reasoning_replay="auto"
        )
        provider._client = http
        logs = tmp_path / "logs"
        brain = NativeBrain(
            NativeBrainConfig(
                model="claude-sonnet-4-6",
                session_log=SessionLogConfig(enabled=True, dir=str(logs)),
            ),
            provider=provider,
        )
        req = _req("read the notes", tmp_path, tools=["Read"])
        req.task_id = 91
        req.user_id = "alice"
        result = brain.execute(req)
        files = sorted((logs / "alice").glob("*.jsonl"))
        records = [json.loads(line) for line in files[0].read_text().splitlines() if line]
        return result, http.bodies, records

    def test_rejected_then_reissued_without_reasoning_then_off_for_the_attempt(
        self, tmp_path, caplog
    ):
        rejection = (
            400,
            ['{"error":{"message":"reasoning_details: invalid signature for block 0"}}'],
        )
        caplog.set_level("WARNING", logger="istota.brain.native")
        result, bodies, records = self._run(
            tmp_path,
            [
                lambda p: _reasoned_read("c1", p),
                rejection,
                lambda p: _reasoned_read("c2", p),
                _TEXT_TURN,
            ],
        )
        assert result.success is True
        assert result.result_text == "done"
        assert len(bodies) == 4

        # The second request replayed the first turn's reasoning and was refused.
        refused = _assistant_wires(bodies[1])
        assert refused[0]["reasoning_details"] == [
            {"type": "reasoning.encrypted", "data": "ZW5j", "index": 0}
        ]
        # The re-issue is the same request without it.
        reissued = bodies[2]
        assert [m.get("tool_call_id") for m in reissued["messages"]] == [
            m.get("tool_call_id") for m in bodies[1]["messages"]
        ]
        assert all("reasoning_details" not in m for m in _assistant_wires(reissued))
        # Off for the rest of the attempt, though turn two carried reasoning too.
        later = _assistant_wires(bodies[3])
        assert len(later) == 2
        assert all("reasoning_details" not in m for m in later)

        errors = [r for r in records if r["type"] == "error"]
        assert [e["kind"] for e in errors] == ["reasoning_rejected"]
        assert "invalid signature" in errors[0]["message"]
        warnings = [r for r in caplog.records if "reasoning" in r.getMessage()]
        assert len(warnings) == 1

    def test_a_rejection_with_nothing_replayed_is_not_reissued(self, tmp_path):
        rejection = (400, ['{"error":{"message":"thinking is not supported"}}'])
        result, bodies, records = self._run(tmp_path, [rejection])
        assert len(bodies) == 1
        assert result.success is False
        assert not [r for r in records if r["type"] == "error" and r.get("kind") == "reasoning_rejected"]


def _read_call(call_id: str, args: dict) -> tuple[int, list[str]]:
    return 200, [
        _sse_chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": call_id,
                        "function": {"name": "Read", "arguments": json.dumps(args)},
                    }
                ]
            }
        ),
        _sse_chunk({}, "tool_calls"),
        "data: [DONE]",
    ]


def _strict_flags(body: dict) -> list:
    return [t["function"].get("strict") for t in body["tools"]]


class TestStrictSchemaRejectionReissue:
    """Stage 6: a refused strict tool schema is re-sent once without it, and
    strict stays off for the rest of the attempt, through the same helper
    as the reasoning refusal."""

    def _run(self, tmp_path, responses, mode="on"):
        from istota.config import SessionLogConfig
        from istota.llm.openai_compat import OpenAICompatibleProvider

        notes = tmp_path / "notes.txt"
        notes.write_text("hello\n")
        http = _ScriptedHttp([r(notes) if callable(r) else r for r in responses])
        provider = OpenAICompatibleProvider(
            api_key="k", base_url="https://x.invalid/v1", strict_tool_schemas=mode
        )
        provider._client = http
        logs = tmp_path / "logs"
        brain = NativeBrain(
            NativeBrainConfig(
                model="claude-sonnet-4-6",
                session_log=SessionLogConfig(enabled=True, dir=str(logs)),
            ),
            provider=provider,
        )
        req = _req("read the notes", tmp_path, tools=["Read"])
        req.task_id = 92
        req.user_id = "alice"
        result = brain.execute(req)
        files = sorted((logs / "alice").glob("*.jsonl"))
        records = [json.loads(line) for line in files[0].read_text().splitlines() if line]
        return result, http.bodies, records

    def test_rejected_then_reissued_without_strict_then_off_for_the_attempt(
        self, tmp_path, caplog
    ):
        rejection = (
            400,
            ['{"error":{"message":"Invalid schema for function Read: strict is not supported"}}'],
        )
        caplog.set_level("WARNING", logger="istota.brain.native")
        result, bodies, records = self._run(
            tmp_path,
            [
                rejection,
                lambda p: _read_call("c1", {"file_path": str(p)}),
                _TEXT_TURN,
            ],
        )
        assert result.success is True
        assert result.result_text == "done"
        assert len(bodies) == 3
        assert _strict_flags(bodies[0]) == [True]
        assert _strict_flags(bodies[1]) == [None]
        assert _strict_flags(bodies[2]) == [None]
        assert bodies[1]["messages"] == bodies[0]["messages"]

        errors = [r for r in records if r["type"] == "error"]
        assert [e["kind"] for e in errors] == ["strict_rejected"]
        assert records[0]["strict_tool_schemas"] is True
        warnings = [r for r in caplog.records if "strict" in r.getMessage()]
        assert len(warnings) == 1

    def test_a_rejection_with_strict_off_is_not_reissued(self, tmp_path):
        rejection = (400, ['{"error":{"message":"Invalid schema for function Read"}}'])
        result, bodies, records = self._run(tmp_path, [rejection], mode="off")
        assert len(bodies) == 1
        assert result.success is False
        assert records[0]["strict_tool_schemas"] is False
        assert not [r for r in records if r.get("kind") == "strict_rejected"]


class TestFactory:
    def test_make_brain_native(self):
        cfg = BrainConfig(kind="native", native=NativeBrainConfig(model="claude-sonnet-4-6"))
        brain = make_brain(cfg)
        assert isinstance(brain, NativeBrain)

    def test_openai_compat_provider_does_not_translate_aliases(self):
        # A non-Anthropic endpoint gets explicit ids, not translated Anthropic
        # aliases (see test_native_resolution.py).
        brain = NativeBrain(NativeBrainConfig(model="qwen-x"), provider=object())
        assert brain.resolve_model_name("opus") == "opus"


class TestClaudeRuntimeEnvDoesNotReachTheTools:
    """ISSUE-390: the Claude runtime credential stops at the native profile.

    ``build_clean_env`` sets ``CLAUDE_CODE_OAUTH_TOKEN`` for every task whatever
    brain will run it. Nothing on the native path reads it — the provider key
    comes from the config — so the only thing it can do is come back out of a
    Bash call as a ``ToolResultMessage`` addressed to whatever provider native
    is pointed at.

    The tools moved into a server process (the tool-server stage), which gives
    the credential **two** carriers rather than one: the ``hello`` frame's
    ``subprocess_env``, which is what a Bash child is handed, and the env the
    server process itself is spawned with. Stripping only the first leaves the
    token in the server's own environment inside the namespace, where a Bash
    child at the same uid in the same PID namespace reads it straight out of
    ``/proc/<server-pid>/environ``. Both are asserted here; the ``/proc`` route
    itself needs a real namespace and is in ``tests/linux/``.
    """

    def _env(self, **extra):
        # PATH is needed for real: ``create_subprocess_exec`` resolves the bare
        # name ``bash`` through the PATH of the env it is handed.
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **extra}

    def _req_with_env(self, tmp_path, **extra):
        req = _req("hi", tmp_path, tools=["Bash"])
        req.env = self._env(**extra)
        return req

    def test_the_hello_frame_carries_no_token_and_everything_else(self, tmp_path):
        req = self._req_with_env(
            tmp_path,
            CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat-fake-for-tests",
            ISTOTA_USER_ID="alice",
        )
        hello = _brain(MockProvider([]))._hello_payload(req)
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in hello["subprocess_env"]
        # The strip is the named set and nothing wider — the rest of the task
        # env is what makes the tools work at all.
        assert hello["subprocess_env"]["ISTOTA_USER_ID"] == "alice"

    async def test_bash_cannot_read_the_token_and_still_sees_everything_else(
        self, tmp_path
    ):
        """End to end through a real server, which is where it actually matters."""
        from tests.test_tool_server import _call, _text

        req = self._req_with_env(
            tmp_path,
            CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat-fake-for-tests",
            ISTOTA_USER_ID="alice",
        )
        brain = _brain(MockProvider([]))
        # The production spawn, not a hand-assembled one: an earlier version of
        # this test built the server itself and passed
        # `env=without_claude_runtime_env(req.env)`, which made the test apply
        # the fix it was meant to be checking. `_start_tool_server` is what the
        # loop calls, so a strip removed from it now fails here.
        server = await brain._start_tool_server(req, asyncio.Event())
        try:
            result = await _call(
                server,
                "Bash",
                {
                    "command": 'echo "tok=[${CLAUDE_CODE_OAUTH_TOKEN:-EMPTY}] '
                               'uid=[${ISTOTA_USER_ID:-EMPTY}]"'
                },
            )
        finally:
            await server.aclose()
        text = _text(result)
        assert "tok=[EMPTY]" in text
        assert "sk-ant-oat-fake-for-tests" not in text
        assert "uid=[alice]" in text

    def test_the_server_process_is_not_spawned_holding_the_token(self, tmp_path):
        """The second carrier, and the one the hello-frame strip does not cover.

        A Bash child gets an explicit env and so does not inherit this one, but
        it runs at the same uid in the same PID namespace as the server and can
        read ``/proc/<server-pid>/environ``. ``merge_proxy_env`` is a second
        route out of the same place: it answers a ``None`` ``subprocess_env``
        with ``dict(os.environ)``.
        """
        req = self._req_with_env(
            tmp_path, CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat-fake-for-tests"
        )
        seen = {}

        async def _record(hello, **kwargs):
            seen.update(kwargs)
            seen["hello"] = hello
            raise RuntimeError("stop here; the spawn env is what we came for")

        brain = _brain(MockProvider([]))
        with patch("istota.session.tools.start_tool_server", _record):
            with contextlib.suppress(Exception):
                asyncio.run(brain._start_tool_server(req, asyncio.Event()))

        assert "CLAUDE_CODE_OAUTH_TOKEN" not in (seen["env"] or {})
        assert seen["env"]["PATH"]
        # The other carrier, recorded on the same call: neither may hold it.
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in (seen["hello"]["subprocess_env"] or {})

    def test_an_empty_task_env_does_not_become_the_daemons(self, tmp_path):
        """The spawn's `or {}`, which is a bigger hole than the one it guards.

        `create_subprocess_exec(env=None)` inherits, and what it would inherit
        is the daemon's environment — the secret key, the mail passwords, every
        forge token — placed inside the namespace where the model's own Bash
        child reads it back off `/proc`. Failing closed is the right direction
        here, so an empty task env spawns an empty server env.
        """
        req = _req("hi", tmp_path, tools=["Bash"])
        req.env = {}
        seen = {}

        async def _record(hello, **kwargs):
            seen.update(kwargs)
            raise RuntimeError("stop here")

        brain = _brain(MockProvider([]))
        with patch("istota.session.tools.start_tool_server", _record):
            with contextlib.suppress(Exception):
                asyncio.run(brain._start_tool_server(req, asyncio.Event()))

        assert seen["env"] == {}, "an empty task env must not spawn an inheriting server"

    def test_the_requests_own_env_is_left_alone(self, tmp_path):
        """The copy matters as much as the strip.

        The same mapping is ``req.env``, which ``ClaudeCodeBrain`` hands to the
        ``claude`` CLI and which ``_run_fallback`` carries across a reroute with
        ``dataclasses.replace`` without rebuilding it. Stripping in place would
        take the credential away from the brain that needs it, on the deployment
        where that token is the only credential there is.
        """
        req = self._req_with_env(
            tmp_path, CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat-fake-for-tests"
        )
        _brain(MockProvider([]))._hello_payload(req)
        assert req.env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat-fake-for-tests"

    def test_an_env_of_nothing_but_the_token_does_not_become_inheritance(
        self, tmp_path
    ):
        """The seam's own failure mode, which the helper's tests cannot see.

        Stripping the only entry leaves `{}`, and `{} or None` is `None` —
        which `ToolEnv` reads as "inherit the parent environment". The parent is
        the daemon, whose environment is where `build_clean_env` read the token
        from, so that collapse would hand the child the whole daemon env and
        every credential in it. The strip has to make the env emptier, never
        wider.
        """
        req = _req("hi", tmp_path, tools=["Bash"])
        req.env = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-fake-for-tests"}
        hello = _brain(MockProvider([]))._hello_payload(req)
        assert hello["subprocess_env"] == {}

    def test_no_env_at_all_still_means_inherit(self, tmp_path):
        """The other side of the same line: an absent env is not the same
        instruction as an emptied one, and this path must not change."""
        req = _req("hi", tmp_path, tools=["Bash"])
        req.env = {}
        hello = _brain(MockProvider([]))._hello_payload(req)
        assert hello["subprocess_env"] is None


class TestCacheAffinityKey:
    """Stage 5: one random `prompt_cache_key` per attempt, shared by the turn,
    summary and recovery calls of that attempt."""

    _OVERFLOW = (400, ['{"error":{"message":"context length exceeded"}}'])
    _SUMMARY = (
        200,
        [_sse_chunk({"content": "## Goal\nx"}), _sse_chunk({}, "stop"), "data: [DONE]"],
    )

    def _provider(self, http, **kw):
        from istota.llm.openai_compat import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider(
            api_key="k", base_url="https://openrouter.ai/api/v1", **kw
        )
        provider._client = http
        return provider

    @staticmethod
    def _no_log():
        # The attempt carries a task id and user, so the default log would be
        # written under the working directory.
        from istota.config import SessionLogConfig

        return SessionLogConfig(enabled=False)

    def _attempt(self, brain, tmp_path, responses):
        http = _ScriptedHttp(responses)
        brain._provider._client = http
        req = _req("hi", tmp_path)
        req.task_id = 4242
        req.user_id = "alice"
        result = brain.execute(req)
        return result, http.bodies

    def test_shared_across_turn_summary_and_recovery_and_new_per_attempt(self, tmp_path):
        brain = _brain(
            self._provider(None, prompt_caching=True, prompt_cache_key=True),
            session_log=self._no_log(),
        )
        result, bodies = self._attempt(
            brain, tmp_path, [self._OVERFLOW, self._SUMMARY, _TEXT_TURN]
        )
        assert result.success is True
        assert len(bodies) == 3  # the overflowed turn, the summary, the continued turn
        keys = {b["prompt_cache_key"] for b in bodies}
        assert len(keys) == 1
        (key,) = keys
        assert len(key) == 32 and int(key, 16) >= 0
        assert "4242" not in key and "alice" not in key
        # The summary is still a one-off: the key rides along, cache writes don't.
        assert "cache_control" not in json.dumps(bodies[1])

        _, second = self._attempt(brain, tmp_path, [_TEXT_TURN])
        assert second[0]["prompt_cache_key"] != key

    def test_off_by_default_on_the_default_endpoint(self, tmp_path):
        brain = NativeBrain(
            NativeBrainConfig(
                provider="anthropic", model="claude-sonnet-4-6", session_log=self._no_log(),
            )
        )
        # The default endpoint speaks the Messages API, which has no such field.
        assert brain._provider.prompt_cache_key is False
        text_turn = (200, _messages_frames([{"type": "text", "text": "done"}], "end_turn", {}))
        result, bodies = self._attempt(brain, tmp_path, [text_turn])
        assert result.success is True, result.result_text
        assert "prompt_cache_key" not in bodies[0]

    def test_the_session_log_header_records_the_resolved_settings(self, tmp_path):
        from istota.config import SessionLogConfig

        logs = tmp_path / "logs"
        brain = _brain(
            self._provider(None, prompt_cache_key=True, prompt_cache_ttl="1h"),
            session_log=SessionLogConfig(enabled=True, dir=str(logs)),
        )
        self._attempt(brain, tmp_path, [_TEXT_TURN])
        files = sorted((logs / "alice").glob("*.jsonl"))
        header = json.loads(files[0].read_text().splitlines()[0])
        assert header["prompt_cache_key"] is True
        assert header["prompt_cache_ttl"] == "1h"

    def test_the_session_log_header_records_the_reasoning_replay_mode(self, tmp_path):
        # ISSUE-841: the provider's mode, not the config default, so a
        # transcript says what the run was set to send.
        from istota.config import SessionLogConfig

        logs = tmp_path / "logs"
        brain = _brain(
            self._provider(None, reasoning_replay="off"),
            session_log=SessionLogConfig(enabled=True, dir=str(logs)),
        )
        self._attempt(brain, tmp_path, [_TEXT_TURN])
        files = sorted((logs / "alice").glob("*.jsonl"))
        header = json.loads(files[0].read_text().splitlines()[0])
        assert header["reasoning_replay"] == "off"


class TestOneHourWritePricing:
    """Stage 5: with `prompt_cache_ttl = "1h"` and no provider-reported cost, a
    cache write is priced at twice input rather than the catalog's 5m price."""

    def _run(self, tmp_path, monkeypatch, ttl, caching=True):
        from istota.brain import native as native_mod
        from istota.llm.catalog import ModelInfo

        info = ModelInfo(
            id="claude-sonnet-4-6",
            context_window=200_000,
            max_output_tokens=16384,
            input_price_per_mtok=3.0,
            cache_write_price_per_mtok=3.75,
        )
        monkeypatch.setattr(native_mod, "get_model_info", lambda model: info)

        class _TtlProvider(MockProvider):
            prompt_cache_ttl = ttl
            prompt_caching = caching

        provider = _TtlProvider(
            [
                AssistantMessage(
                    content=[TextContent(text="done")],
                    usage=Usage(cache_write_tokens=1_000_000, cost_usd=None),
                    stop_reason="end_turn",
                )
            ]
        )
        return _brain(provider).execute(_req("hi", tmp_path))

    def test_1h_writes_cost_twice_input(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, "1h").usage.cost_usd == 6.0

    def test_5m_writes_keep_the_catalog_price(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, "5m").usage.cost_usd == 3.75

    def test_1h_on_an_unmarked_model_keeps_the_catalog_price(self, tmp_path, monkeypatch):
        monkeypatch.setattr(MockProvider, "prompt_caching_for", lambda self, model: False, raising=False)
        assert self._run(tmp_path, monkeypatch, "1h").usage.cost_usd == 3.75

    def test_1h_without_caching_keeps_the_catalog_price(self, tmp_path, monkeypatch):
        # No breakpoints, so no ttl on the wire: the write was not a 1h write.
        run = self._run(tmp_path, monkeypatch, "1h", caching=False)
        assert run.usage.cost_usd == 3.75


class TestHomeProviderCatalogueRecord:
    """ISSUE-1313: on its home provider native asks the catalogue for the model
    as that provider serves it (`<provider>/<id>`), so a bare Claude id on the
    `anthropic` provider gets the shipped record, not the 200k default with no
    reasoning and no price."""

    def teardown_method(self):
        from istota.llm.catalog import set_model_overrides

        set_model_overrides({})

    def _brain(self, provider, *, spec_id="anthropic", kind="anthropic", model, effort=""):
        from istota.llm.providers import ProviderSpec

        spec = ProviderSpec(id=spec_id, kind=kind, base_url="https://api.anthropic.com")
        return NativeBrain(NativeBrainConfig(model=model, effort=effort), provider=provider, spec=spec)

    def test_a_bare_claude_id_on_the_anthropic_provider_sends_its_effort(self, tmp_path):
        from istota.brain.claude_code import OPUS
        from istota.llm.catalog import get_model_info

        provider = MockProvider([
            AssistantMessage(
                content=[TextContent(text="done")],
                usage=Usage(input_tokens=1_000_000, output_tokens=0, cost_usd=None),
                stop_reason="end_turn",
            )
        ])
        brain = self._brain(provider, model=OPUS, effort="medium")
        req = _req("hi", tmp_path)
        req.model = ""
        result = brain.execute(req)

        shipped = get_model_info(f"anthropic/{OPUS}")
        assert provider.calls[0]["reasoning_effort"] == "medium"
        assert result.effort_used == "medium"
        assert brain._model_info(OPUS).context_window == shipped.context_window
        assert result.usage.cost_usd == pytest.approx(shipped.input_price_per_mtok)

    def test_a_legacy_bare_id_override_still_applies_over_the_record(self):
        from istota.brain.claude_code import OPUS
        from istota.llm.catalog import set_model_overrides

        set_model_overrides({OPUS: {"context_window": 123}})
        info = self._brain(None, model=OPUS)._model_info(OPUS)
        assert info.context_window == 123
        assert info.reasoning is True

    def test_a_model_the_provider_does_not_list_falls_back_to_the_bare_id(self):
        from istota.llm.catalog import set_model_overrides

        set_model_overrides({"qwen-local": {"context_window": 7}})
        brain = self._brain(None, spec_id="local", kind="openai_compat", model="qwen-local")
        assert brain._model_info("qwen-local").context_window == 7


def _messages_frames(blocks: list[dict], stop_reason: str, usage: dict) -> list[str]:
    """One Messages API stream: `message_start` with ``usage``, the blocks as
    whole content blocks (each opened, given one delta, closed), the stop."""
    events: list[dict] = [{
        "type": "message_start",
        "message": {"id": "msg_1", "type": "message", "role": "assistant", "content": [], "usage": usage},
    }]
    for index, block in enumerate(blocks):
        if block["type"] == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
            deltas = [
                {"type": "thinking_delta", "thinking": ""},
                {"type": "signature_delta", "signature": block["signature"]},
            ]
        elif block["type"] == "text":
            start = {"type": "text", "text": ""}
            deltas = [{"type": "text_delta", "text": block["text"]}]
        else:
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]
        events.append({"type": "content_block_start", "index": index, "content_block": start})
        for delta in deltas:
            events.append({"type": "content_block_delta", "index": index, "delta": delta})
        events.append({"type": "content_block_stop", "index": index})
    events.append({"type": "message_delta", "delta": {"stop_reason": stop_reason}, "usage": {"output_tokens": 40}})
    events.append({"type": "message_stop"})
    lines: list[str] = []
    for event in events:
        lines += [f"event: {event['type']}", f"data: {json.dumps(event)}", ""]
    return lines


class TestAnthropicProviderThroughTheRealFactory:
    """The anthropic provider end to end: `make_brain` on an `anthropic`
    spec, `make_provider` left real, only the HTTP client replaced. One tool
    call, so the second request has to carry the first turn back."""

    _KEY = "sk-ant-integration-key"

    def test_a_tool_turn_caches_thinks_and_replays(self, tmp_path, monkeypatch):
        from istota.config import config_from_document
        from istota.llm.anthropic_messages import AnthropicMessagesProvider
        from istota.llm.catalog import get_model_info

        from ._fake_http import FakeClient, FakeStreamResponse

        server = TestArgumentsThatAreNotAnObject._RecordingServer()

        async def _fake_start(self, req, abort):
            return server

        monkeypatch.setattr(NativeBrain, "_start_tool_server", _fake_start)
        logs = tmp_path / "logs"
        config = config_from_document({
            "brain": {"kind": "native", "native": {
                "provider": "anthropic",
                "model": "claude-opus-5-5",
                "effort": "high",
                "session_log": {"enabled": True, "dir": str(logs)},
            }},
            "providers": {"anthropic": {"api_key": self._KEY}},
        })
        brain = make_brain(config.brain)
        assert isinstance(brain._provider, AnthropicMessagesProvider)

        signed = {"type": "thinking", "thinking": "", "signature": "sig-turn-1"}
        call = {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "notes.txt"}}
        http = FakeClient(responses=[
            FakeStreamResponse(200, lines=_messages_frames(
                [signed, {"type": "text", "text": "Reading it."}, call],
                "tool_use",
                {"input_tokens": 40, "cache_creation_input_tokens": 2500,
                 "cache_read_input_tokens": 0, "output_tokens": 1},
            )),
            FakeStreamResponse(200, lines=_messages_frames(
                [{"type": "text", "text": "done"}],
                "end_turn",
                {"input_tokens": 60, "cache_creation_input_tokens": 90,
                 "cache_read_input_tokens": 2500, "output_tokens": 1},
            )),
        ])
        brain._provider._client = http

        req = _req("read the notes", tmp_path, tools=["Read"])
        req.model = "claude-opus-5-5"
        req.task_id = 77
        req.user_id = "alice"
        result = brain.execute(req)

        assert result.success is True, result.result_text
        assert result.result_text == "done"
        assert [name for name, _args in server.calls] == ["Read"]
        assert http.paths == ["/messages", "/messages"]
        first, second = http.bodies

        # Turn 1: the clamped effort, adaptive thinking, and the breakpoints on
        # the tools, the system block and the one user message.
        assert first["model"] == "claude-opus-5-5"
        assert first["thinking"] == {"type": "adaptive"}
        assert first["output_config"] == {"effort": "high"}
        assert "cache_control" in first["system"][0]
        assert "cache_control" in first["tools"][-1]
        assert "cache_control" in first["messages"][0]["content"][-1]

        # Turn 2: the assistant turn verbatim and in wire order, then the
        # tool result opening the next user turn.
        assistant = second["messages"][1]
        assert assistant["role"] == "assistant"
        assert assistant["content"] == [
            signed,
            {"type": "text", "text": "Reading it."},
            {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "notes.txt"}},
        ]
        assert second["messages"][2]["content"][0]["type"] == "tool_result"
        assert second["messages"][2]["content"][0]["tool_use_id"] == "toolu_1"
        assert "cache_control" in second["messages"][-1]["content"][-1]

        # Billed input is Anthropic's own input_tokens, which leaves reads and
        # writes out, so each is priced once at its own rate.
        assert result.usage.cache_read_tokens == 2500
        assert result.usage.cache_write_tokens == 2590
        assert result.usage.billed_input_tokens == 40 + 60
        assert result.usage.output_tokens == 80
        shipped = get_model_info("anthropic/claude-opus-5-5")
        assert result.usage.cost_usd == pytest.approx((
            100 * shipped.input_price_per_mtok
            + 2500 * shipped.cache_read_price_per_mtok
            + 2590 * shipped.cache_write_price_per_mtok
            + 80 * shipped.output_price_per_mtok
        ) / 1_000_000)

        log_file = next((logs / "alice").glob("*.jsonl"))
        header = json.loads(log_file.read_text().splitlines()[0])
        assert header["api"] == "messages"
        assert header["thinking"] == "adaptive"
        assert header["prompt_caching"] is True
        assert self._KEY not in log_file.read_text()
