"""``effective_output_cap``: what native asks a model for, bounded by its record."""

import dataclasses

import pytest

from istota.brain._resolve import effective_output_cap, wanted_output_cap
from istota.config import NativeBrainConfig
from istota.llm.catalog import _DEFAULT

DEFAULT_CAP = NativeBrainConfig().max_tokens


def _info(**fields):
    return dataclasses.replace(_DEFAULT, id="m", **fields)


@pytest.mark.parametrize(
    "fields, configured, window, sent",
    [
        pytest.param({"max_output_tokens": 128000}, 32000, 1_000_000, 32000, id="nothing-applies"),
        pytest.param(
            {"output_cap": 64000, "max_output_tokens": 128000}, 32000, 1_000_000, 64000,
            id="per-model-cap-raises",
        ),
        pytest.param(
            {"output_cap": 4000, "max_output_tokens": 128000}, 32000, 1_000_000, 4000,
            id="per-model-cap-lowers",
        ),
        pytest.param(
            {"output_cap": 200000, "max_output_tokens": 128000}, 32000, 1_000_000, 128000,
            id="cap-above-the-model-limit",
        ),
        pytest.param(
            {"output_cap": 64000, "max_output_tokens": 64000}, 32000, 200_000, 50000,
            id="window-bounds-an-explicit-cap",
        ),
        pytest.param({}, 32000, 200_000, 32000, id="unknown-model"),
        pytest.param({}, 32000, 128_000, 32000, id="quarter-is-exactly-the-default"),
        pytest.param({}, 32000, 8000, 2000, id="small-window"),
        pytest.param({"max_output_tokens": 16384}, 32000, 200_000, 16384, id="stated-16384"),
        pytest.param({}, 32000, 0, 32000, id="unknown-window"),
        pytest.param({}, 32000, 3, 1, id="never-below-one"),
    ],
)
def test_the_cap_sent(fields, configured, window, sent):
    assert effective_output_cap(_info(**fields), configured, window) == sent


@pytest.mark.parametrize("bad", ["64000", 0, -5, True, None, 64000.0])
def test_a_per_model_cap_that_is_not_a_positive_int_is_unset(bad):
    assert effective_output_cap(_info(output_cap=bad), 20000, 1_000_000) == 20000


@pytest.mark.parametrize("bad", ["8192", -5, True, None])
def test_a_model_limit_that_is_not_a_positive_int_is_unknown(bad):
    assert effective_output_cap(_info(max_output_tokens=bad), 20000, 1_000_000) == 20000


@pytest.mark.parametrize("bad", ["20000", 0, -5, True, None])
def test_an_unusable_configured_cap_falls_back_to_the_default(bad):
    assert effective_output_cap(_info(), bad, 1_000_000) == DEFAULT_CAP
    assert effective_output_cap(_info(max_output_tokens=9000), bad, 1_000_000) == 9000


@pytest.mark.parametrize("bad", ["8000", -5, True, None])
def test_an_unusable_window_does_not_bound(bad):
    assert effective_output_cap(_info(), 20000, bad) == 20000


def test_the_wanted_cap_is_unbounded():
    info = _info(output_cap=200000, max_output_tokens=128000)
    assert wanted_output_cap(info, 32000) == 200000
    assert wanted_output_cap(_info(max_output_tokens=8000), 32000) == 32000
