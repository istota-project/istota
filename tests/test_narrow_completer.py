"""`executor.build_narrow_completer`: the one cheap classifier completer.

The speech gate's own tests (`test_speech_gate_classifier.py`) cover the
wrapper over it unchanged; these cover the parameters a second caller, the
money classifier, passes: its model, timeout, origin and log label, on both
brain kinds.
"""

import json
import subprocess
from unittest.mock import patch

import pytest

from istota import db
from istota.config import BrainConfig, Config, NativeBrainConfig
from istota.executor import build_narrow_completer


@pytest.fixture
def config(tmp_path):
    cfg = Config()
    cfg.db_path = tmp_path / "istota.db"
    cfg.temp_dir = tmp_path / "temp"
    cfg.temp_dir.mkdir()
    db.init_db(cfg.db_path)
    return cfg


def _envelope(answer):
    return json.dumps({
        "type": "result", "subtype": "success", "is_error": False,
        "result": answer, "num_turns": 1, "stop_reason": "end_turn",
        "session_id": "00000000-0000-0000-0000-000000000000",
        "total_cost_usd": 0.0001,
        "usage": {"input_tokens": 12, "output_tokens": 7},
        "modelUsage": {"claude-haiku-4-5-20251001": {
            "inputTokens": 300, "outputTokens": 7, "cacheReadInputTokens": 0,
            "cacheCreationInputTokens": 0, "costUSD": 0.0001,
            "contextWindow": 200000, "maxOutputTokens": 32000,
        }},
    })


def _money(config):
    return build_narrow_completer(
        config, user_id="alice", source_type="money", model="fast", timeout=9.0,
        origin="money_classifier", label="Money transaction classifier",
    )


@patch("istota.brain.claude_code.subprocess.run")
def test_the_cli_path_uses_the_callers_timeout_and_origin(mock_run, config):
    mock_run.return_value = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=_envelope('{"rows": []}'), stderr="",
    )
    assert _money(config)("prompt") == '{"rows": []}'
    assert "--model" in mock_run.call_args.args[0]
    assert mock_run.call_args.kwargs["timeout"] == 9
    with db.get_db(config.db_path) as conn:
        rows = conn.execute(
            "SELECT origin, task_id, user_id, source_type, output_tokens FROM task_usage"
        ).fetchall()
    assert [tuple(r) for r in rows] == [("money_classifier", None, "alice", "money", 7)]


@patch("istota.brain.claude_code.subprocess.run")
def test_the_cli_path_logs_under_the_callers_label(mock_run, config, caplog):
    mock_run.side_effect = subprocess.TimeoutExpired(cmd="claude", timeout=9)
    with caplog.at_level("WARNING"):
        assert _money(config)("prompt") is None
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("Money transaction classifier") for m in messages), messages
    assert not any("Speech gate" in m for m in messages), messages


def test_the_native_path_uses_the_callers_model_and_closes(config):
    config.brain = BrainConfig(
        kind="native", native=NativeBrainConfig(model="big/model", api_key="k"),
    )
    seen = []

    def _fake(native, timeout, *, spec=None, on_usage=None, close_after_call=False):
        seen.append((native.model, timeout, close_after_call))
        return lambda _p: '{"rows": []}'

    with patch("istota.executor._build_native_completer", side_effect=_fake), \
            patch("istota.llm.providers.user_provider_key",
                  side_effect=AssertionError("an internal call never reads a user's key")):
        completer = build_narrow_completer(
            config, user_id="alice", source_type="money", model="small/model",
            timeout=9.0, origin="money_classifier", label="Money transaction classifier",
        )
        assert completer("prompt") == '{"rows": []}'
    assert seen == [("small/model", 9.0, True)]
