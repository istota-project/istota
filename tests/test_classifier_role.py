"""The `classifier` role (#1318).

A fourth canonical role for the cheap classifier calls (the speech gate, the
money transaction classifier, conversation triage, the confirmation detector,
the held mail reply classifier).
With no target of its own it resolves as `fast` does, on every brain and
whatever `fast` is bound to, so an install that never sets it sees no change.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota.brain import set_alias_overrides
from istota.brain._aliases import CANONICAL_ROLES, is_portable_alias
from istota.brain._resolve import Resolution, select_for_person
from istota.brain.claude_code import ClaudeCodeBrain, cli_model_name, cli_resolve_alias
from istota.brain.native import NativeBrain
from istota.config import BrainConfig, Config, NativeBrainConfig
from istota.executor import (
    _build_triage_completer,
    build_narrow_completer,
    build_speech_gate_completer,
)
from istota.rooms.offers import classify_reply


@pytest.fixture(autouse=True)
def _clear_aliases():
    set_alias_overrides({})
    yield
    set_alias_overrides({})


def _cfg(tmp_path, kind="claude_code"):
    c = Config()
    c.db_path = tmp_path / "istota.db"
    c.brain = BrainConfig(kind=kind, native=NativeBrainConfig(model="native-floor", api_key="k"))
    return c


def _native():
    return NativeBrain(NativeBrainConfig(model="native-floor"))


class TestTheRole:
    def test_it_is_canonical_and_portable(self):
        assert "classifier" in CANONICAL_ROLES
        assert is_portable_alias("classifier")
        assert is_portable_alias("classifier:low")

    def test_unset_it_resolves_as_fast_on_the_cli(self):
        assert cli_model_name("classifier") == cli_model_name("fast")
        assert cli_model_name("classifier")

    def test_unset_it_resolves_as_fast_on_native(self):
        assert _native().resolve_model_name("classifier") == "native-floor"

    def test_it_follows_a_rebound_fast_on_both_brains(self):
        set_alias_overrides({
            "fast": {"anthropic": "sonnet", "openai_compat": "z-ai/glm-5-flash"},
        })
        assert cli_model_name("classifier") == cli_model_name("sonnet")
        assert _native().resolve_model_name("classifier") == "z-ai/glm-5-flash"

    def test_its_own_target_moves_it_and_nothing_else(self):
        fast_cli, general_cli = cli_model_name("fast"), cli_model_name("general")
        set_alias_overrides({
            "classifier": {"anthropic": "sonnet", "openai_compat": "some-classifier"},
        })
        assert cli_model_name("classifier") == cli_model_name("sonnet")
        assert cli_model_name("fast") == fast_cli
        assert cli_model_name("general") == general_cli
        native = _native()
        assert native.resolve_model_name("classifier") == "some-classifier"
        assert native.resolve_model_name("fast") == "native-floor"
        assert native.resolve_model_name("general") == "native-floor"

    def test_a_flat_target_applies_to_both_brains(self):
        set_alias_overrides({"classifier": "sonnet"})
        assert cli_model_name("classifier") == cli_model_name("sonnet")

    def test_an_effort_only_target_keeps_fasts_model(self):
        set_alias_overrides({
            "fast": {"anthropic": "sonnet", "openai_compat": "z-ai/glm-5-flash"},
            "classifier": {"anthropic": {"effort": "low"}, "openai_compat": {"effort": "low"}},
        })
        assert cli_resolve_alias("classifier") == (cli_model_name("sonnet"), "low")
        assert _native().resolve_alias("classifier") == ("z-ai/glm-5-flash", "low")

    def test_both_brains_list_it(self):
        assert "classifier" in [a for a, _m, _e in ClaudeCodeBrain().list_aliases()]
        assert "classifier" in [a for a, _m, _e in _native().list_aliases()]

    def test_a_person_selects_it_as_they_select_fast(self, tmp_path):
        cfg = _cfg(tmp_path)
        picked = select_for_person("classifier", cfg, kind="claude_code", provider=None, is_admin=False)
        fast = select_for_person("fast", cfg, kind="claude_code", provider=None, is_admin=False)
        assert isinstance(picked.resolution, Resolution)
        assert picked.model == "classifier"
        assert picked.resolution.ref == fast.resolution.ref


class TestTheCallerDefaults:
    def test_the_classifier_settings_default_to_the_role(self):
        cfg = Config()
        assert cfg.speech_gate.model == "classifier"
        assert cfg.money.classifier_model == "classifier"
        assert cfg.conversation.selection_model == "classifier"
        assert cfg.email.draft_reply_model == "classifier"
        assert cfg.security.outbound.url_classifier_model == "classifier"


def _cli_model(build):
    seen = {}

    def _capture(prompt, model, timeout, config, sink, **_kw):
        seen["model"] = model
        return None

    with patch("istota.context._claude_cli_triage", side_effect=_capture):
        completer = build()
        completer("prompt")
    return seen["model"]


def _native_model(build):
    seen = {}

    def _capture(native, timeout, **_kw):
        seen["model"] = native.model
        return lambda _p: None

    with patch("istota.executor._build_native_completer", side_effect=_capture):
        build()
    return seen["model"]


class TestTheCallers:
    """Each caller's default resolves as `fast` did, and moves with the role."""

    def _gate(self, cfg):
        return lambda: build_speech_gate_completer(cfg, user_id="alice", source_type="talk")

    def _money(self, cfg):
        return lambda: build_narrow_completer(
            cfg, user_id="alice", source_type="talk", model=cfg.money.classifier_model,
            timeout=5, origin="money_classify", label="Money classifier",
        )

    def _draft_reply(self, cfg):
        # Through classify_reply itself, which builds and calls its completer
        # in one go; the returned no-op is what the helpers call afterwards.
        def build():
            classify_reply(cfg, user_id="alice", surface="whatsapp", text="send it")
            return lambda _p: None
        return build

    def _triage(self, cfg):
        task = SimpleNamespace(source_type="talk", user_id="alice", brain=None)
        return lambda: _build_triage_completer(task, cfg)

    @pytest.mark.parametrize("caller", ["_gate", "_money", "_draft_reply"])
    def test_cli_default_is_fasts_model(self, tmp_path, caller):
        cfg = _cfg(tmp_path)
        assert _cli_model(getattr(self, caller)(cfg)) == cli_model_name("fast")

    @pytest.mark.parametrize("caller", ["_gate", "_money", "_draft_reply", "_triage"])
    def test_native_default_is_fasts_model(self, tmp_path, caller):
        cfg = _cfg(tmp_path, "native")
        assert _native_model(getattr(self, caller)(cfg)) == "native-floor"

    @pytest.mark.parametrize("caller", ["_gate", "_money", "_draft_reply"])
    def test_cli_moves_with_the_role(self, tmp_path, caller):
        set_alias_overrides({"classifier": {"anthropic": "sonnet"}})
        cfg = _cfg(tmp_path)
        assert _cli_model(getattr(self, caller)(cfg)) == cli_model_name("sonnet")

    @pytest.mark.parametrize("caller", ["_gate", "_money", "_draft_reply", "_triage"])
    def test_native_moves_with_the_role(self, tmp_path, caller):
        set_alias_overrides({"classifier": {"openai_compat": "some-classifier"}})
        cfg = _cfg(tmp_path, "native")
        assert _native_model(getattr(self, caller)(cfg)) == "some-classifier"

    def test_a_per_caller_setting_still_wins(self, tmp_path):
        set_alias_overrides({"classifier": {"openai_compat": "some-classifier"}})
        cfg = _cfg(tmp_path, "native")
        cfg.speech_gate.model = "z-ai/glm-5-air"
        assert _native_model(self._gate(cfg)) == "z-ai/glm-5-air"
