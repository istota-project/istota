"""Per-session cost and token telemetry (Crush refinement item 6)."""

import json

import pytest

from istota.llm.catalog import ModelInfo
from istota.llm.openai_compat import OpenAICompatibleProvider
from istota.llm.provider import StreamDone
from istota.llm.types import Usage
from istota.session.usage import TaskUsage, cache_write_multiplier_for_ttl, price_usage
from istota.usage.telemetry import from_task_usage


class TestPriceUsage:
    def test_zero_price_catalog_yields_zero_cost(self):
        info = ModelInfo(id="m", context_window=200_000, max_output_tokens=16384)
        usage = Usage(input_tokens=1000, output_tokens=2000)
        assert price_usage(usage, info) == 0.0

    def test_prices_each_token_class(self):
        info = ModelInfo(
            id="m",
            context_window=200_000,
            max_output_tokens=16384,
            input_price_per_mtok=3.0,
            output_price_per_mtok=15.0,
            cache_read_price_per_mtok=0.3,
            cache_write_price_per_mtok=3.75,
        )
        # input_tokens is the whole prompt, cache reads included (OpenAI-compat
        # prompt_tokens), so 1M of the 2M is uncached.
        usage = Usage(
            input_tokens=2_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
        )
        # 3 + 15 + 0.3 + 3.75
        assert price_usage(usage, info) == pytest.approx(22.05)

    def test_cached_reads_are_not_also_priced_as_input(self):
        # ISSUE-1165: 100k prompt, 90k of it cache reads.
        usage = Usage(input_tokens=100_000, cache_read_tokens=90_000)
        info = ModelInfo(
            id="m",
            context_window=200_000,
            max_output_tokens=16384,
            input_price_per_mtok=3.0,
            cache_read_price_per_mtok=0.3,
        )
        assert price_usage(usage, info) == pytest.approx(0.057)

    def test_partial_million(self):
        info = ModelInfo(
            id="m",
            context_window=200_000,
            max_output_tokens=16384,
            input_price_per_mtok=3.0,
        )
        usage = Usage(input_tokens=500_000)
        assert price_usage(usage, info) == 1.5


async def test_cached_prompt_tokens_are_priced_once_through_the_parser():
    """ISSUE-1165, through the OpenAI-compatible parser and the telemetry row."""
    end = {
        "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 100_000,
            "completion_tokens": 0,
            "prompt_tokens_details": {"cached_tokens": 90_000},
        },
    }

    async def _lines():
        yield f"data: {json.dumps(end)}"
        yield "data: [DONE]"

    provider = OpenAICompatibleProvider(api_key="k", base_url="http://x")
    events = [e async for e in provider._parse_sse_lines(_lines(), "m")]
    done = [e for e in events if isinstance(e, StreamDone)][0]
    info = ModelInfo(
        id="m",
        context_window=200_000,
        max_output_tokens=16384,
        input_price_per_mtok=3.0,
        output_price_per_mtok=15.0,
        cache_read_price_per_mtok=0.3,
        cache_write_price_per_mtok=3.75,
    )
    tu = TaskUsage()
    tu.add(done.message.usage, info)
    row = from_task_usage(tu)
    assert row.billed_input_tokens == 10_000
    assert tu.cost_usd == pytest.approx(0.057)


class TestTaskUsage:
    def test_add_accumulates_tokens_and_turns(self):
        info = ModelInfo(id="m", context_window=200_000, max_output_tokens=16384)
        tu = TaskUsage()
        tu.add(Usage(input_tokens=10, output_tokens=5), info)
        tu.add(Usage(input_tokens=20, output_tokens=7, cache_read_tokens=3), info)
        assert tu.input_tokens == 30
        assert tu.output_tokens == 12
        assert tu.cache_read_tokens == 3
        assert tu.turns == 2

    def test_add_without_a_turn_keeps_the_tokens(self):
        info = ModelInfo(id="m", context_window=200_000, max_output_tokens=16384)
        tu = TaskUsage()
        tu.add(Usage(input_tokens=10, output_tokens=5), info)
        tu.add(Usage(input_tokens=700, output_tokens=40), info, count_turn=False)
        assert tu.input_tokens == 710
        assert tu.output_tokens == 45
        assert tu.turns == 1

    def test_add_accumulates_cost(self):
        info = ModelInfo(
            id="m",
            context_window=200_000,
            max_output_tokens=16384,
            input_price_per_mtok=3.0,
            output_price_per_mtok=15.0,
        )
        tu = TaskUsage()
        tu.add(Usage(input_tokens=1_000_000, output_tokens=1_000_000), info)
        assert tu.cost_usd == 18.0

    def test_provider_reported_cost_preferred_over_catalog(self):
        # Catalog has real prices, but the provider reported its own cost —
        # the reported figure wins (OpenRouter markup would differ from ours).
        info = ModelInfo(
            id="m",
            context_window=200_000,
            max_output_tokens=16384,
            input_price_per_mtok=3.0,
            output_price_per_mtok=15.0,
        )
        tu = TaskUsage()
        tu.add(
            Usage(input_tokens=1_000_000, output_tokens=1_000_000, cost_usd=0.42),
            info,
        )
        assert tu.cost_usd == 0.42

    def test_falls_back_to_catalog_when_no_reported_cost(self):
        info = ModelInfo(
            id="m",
            context_window=200_000,
            max_output_tokens=16384,
            input_price_per_mtok=3.0,
        )
        tu = TaskUsage()
        tu.add(Usage(input_tokens=1_000_000, cost_usd=None), info)
        assert tu.cost_usd == 3.0

    def test_reported_zero_cost_respected_not_recomputed(self):
        # A genuine free turn (reported 0.0) must not silently fall back to
        # catalog pricing — None means "unreported", 0.0 means "free".
        info = ModelInfo(
            id="m",
            context_window=200_000,
            max_output_tokens=16384,
            input_price_per_mtok=3.0,
        )
        tu = TaskUsage()
        tu.add(Usage(input_tokens=1_000_000, cost_usd=0.0), info)
        assert tu.cost_usd == 0.0

    def test_merge_rolls_subagent_into_parent(self):
        parent = TaskUsage(input_tokens=10, output_tokens=5, cost_usd=1.0, turns=1)
        child = TaskUsage(input_tokens=20, output_tokens=8, cost_usd=2.0, turns=3)
        parent.merge(child)
        assert parent.input_tokens == 30
        assert parent.output_tokens == 13
        assert parent.cost_usd == 3.0
        assert parent.turns == 4


def _priced():
    return ModelInfo(
        id="m",
        context_window=200_000,
        max_output_tokens=16384,
        input_price_per_mtok=3.0,
        cache_write_price_per_mtok=3.75,
    )


class TestCacheWriteMultiplier:
    """Stage 5: a 1h cache write costs 2x input, against the catalog's one
    (5-minute) write price."""

    def test_1h_prices_writes_at_twice_input(self):
        usage = Usage(cache_write_tokens=1_000_000)
        assert price_usage(usage, _priced(), cache_write_multiplier=2.0) == 6.0

    def test_no_multiplier_keeps_the_catalog_write_price(self):
        usage = Usage(cache_write_tokens=1_000_000)
        assert price_usage(usage, _priced()) == 3.75

    def test_the_multiplier_touches_writes_only(self):
        usage = Usage(input_tokens=1_000_000, cache_write_tokens=1_000_000)
        assert price_usage(usage, _priced(), cache_write_multiplier=2.0) == 9.0

    def test_task_usage_add_carries_it(self):
        tu = TaskUsage()
        tu.add(Usage(cache_write_tokens=1_000_000), _priced(), cache_write_multiplier=2.0)
        assert tu.cost_usd == 6.0

    def test_a_reported_cost_still_wins(self):
        tu = TaskUsage()
        tu.add(
            Usage(cache_write_tokens=1_000_000, cost_usd=0.5),
            _priced(),
            cache_write_multiplier=2.0,
        )
        assert tu.cost_usd == 0.5

    def test_the_ttl_rule(self):
        assert cache_write_multiplier_for_ttl("1h") == 2.0
        assert cache_write_multiplier_for_ttl("5m") is None
        assert cache_write_multiplier_for_ttl("") is None
