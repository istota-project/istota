"""Tests for the experimental feature flag mechanism."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import click
from click.testing import CliRunner

from istota.config import Config, ExperimentalConfig, load_config
from istota.experimental import (
    KNOWN_FEATURES,
    enabled_features,
    enabled_features_from_env,
    requires_feature,
)


class TestExperimentalConfig:
    def test_default_empty(self):
        cfg = ExperimentalConfig()
        assert cfg.features == []
        assert cfg.is_enabled("money_tax") is False

    def test_is_enabled_match(self):
        cfg = ExperimentalConfig(features=["money_tax", "money_wash_sales"])
        assert cfg.is_enabled("money_tax") is True
        assert cfg.is_enabled("money_wash_sales") is True
        assert cfg.is_enabled("nope") is False


class TestLoadConfigExperimental:
    def _write(self, tmp_path: Path, body: str) -> Path:
        p = tmp_path / "config.toml"
        p.write_text(body)
        return p

    def test_no_section_yields_empty(self, tmp_path):
        path = self._write(tmp_path, "namespace = 'istota'\n")
        cfg = load_config(path)
        assert cfg.experimental.features == []

    def test_populated_section(self, tmp_path):
        path = self._write(tmp_path, (
            "[experimental]\n"
            "features = ['money_tax', 'money_wash_sales']\n"
        ))
        cfg = load_config(path)
        assert cfg.experimental.features == ["money_tax", "money_wash_sales"]
        assert cfg.experimental.is_enabled("money_tax")

    def test_unknown_feature_logs_warning(self, tmp_path, caplog):
        path = self._write(tmp_path, (
            "[experimental]\n"
            "features = ['money_tax', 'totally_made_up']\n"
        ))
        with caplog.at_level(logging.WARNING, logger="istota.config"):
            cfg = load_config(path)
        assert "totally_made_up" in caplog.text
        # Known features still load; unknown ones come through but warn
        assert "totally_made_up" in cfg.experimental.features
        assert "money_tax" in cfg.experimental.features


class TestEnabledFeaturesFromEnv:
    def test_unset(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
        assert enabled_features_from_env() == frozenset()

    def test_empty_string(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_EXPERIMENTAL_FEATURES", "")
        assert enabled_features_from_env() == frozenset()

    def test_csv_parses(self, monkeypatch):
        monkeypatch.setenv(
            "ISTOTA_EXPERIMENTAL_FEATURES", "money_tax,money_wash_sales",
        )
        assert enabled_features_from_env() == frozenset(
            {"money_tax", "money_wash_sales"},
        )

    def test_whitespace_tolerated(self, monkeypatch):
        monkeypatch.setenv(
            "ISTOTA_EXPERIMENTAL_FEATURES", " money_tax , money_wash_sales , ",
        )
        assert enabled_features_from_env() == frozenset(
            {"money_tax", "money_wash_sales"},
        )


class TestRequiresFeature:
    """The decorator runs inside a Click command — we exercise it via a
    fake command and ``CliRunner`` so the decorator stack matches real use."""

    def _make_command(self, flag: str) -> click.Command:
        @click.command()
        @requires_feature(flag)
        def cmd():
            print(json.dumps({"status": "ok", "value": 42}))

        return cmd

    def test_off_emits_error_envelope_and_exits_1(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
        runner = CliRunner()
        result = runner.invoke(self._make_command("money_tax"))
        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["status"] == "error"
        assert "money_tax" in payload["error"]
        assert "experimental" in payload["error"]

    def test_on_passes_through(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_EXPERIMENTAL_FEATURES", "money_tax")
        runner = CliRunner()
        result = runner.invoke(self._make_command("money_tax"))
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["status"] == "ok"
        assert payload["value"] == 42

    def test_other_flag_doesnt_let_through(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_EXPERIMENTAL_FEATURES", "money_wash_sales")
        runner = CliRunner()
        result = runner.invoke(self._make_command("money_tax"))
        assert result.exit_code == 1


class TestEnabledFeatures:
    """One rule for the active set: the propagated variable, else the config."""

    def test_config_used_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
        config = Config(experimental=ExperimentalConfig(features=["money_tax"]))
        assert enabled_features(config) == frozenset({"money_tax"})

    def test_env_wins_when_set(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_EXPERIMENTAL_FEATURES", "money_wash_sales")
        config = Config(experimental=ExperimentalConfig(features=["money_tax"]))
        assert enabled_features(config) == frozenset({"money_wash_sales"})

    def test_no_config_no_env_is_empty(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
        assert enabled_features(None) == frozenset()


class TestRequiresFeatureReadsContextConfig:
    """With no variable, the gate reads the config on the Click context's object."""

    class _Obj:
        def __init__(self, features):
            self.framework_config = Config(
                experimental=ExperimentalConfig(features=features),
            )

    def _group(self) -> click.Group:
        @click.group()
        def grp():
            pass

        @grp.command()
        @requires_feature("money_tax")
        def cmd():
            print(json.dumps({"status": "ok"}))

        return grp

    def test_config_flag_lets_through(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
        result = CliRunner().invoke(self._group(), ["cmd"], obj=self._Obj(["money_tax"]))
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["status"] == "ok"

    def test_config_without_flag_refuses(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
        result = CliRunner().invoke(self._group(), ["cmd"], obj=self._Obj([]))
        assert result.exit_code == 1
        assert "money_tax" in json.loads(result.output)["error"]


class TestRegistry:
    def test_known_features(self):
        assert "money_tax" in KNOWN_FEATURES
        assert "money_wash_sales" in KNOWN_FEATURES

    def test_assignments_left_experimental(self):
        assert "skill_assignment" not in KNOWN_FEATURES


class TestIsModuleEnabled:
    def test_standard_modules_on_by_default(self):
        cfg = Config()
        assert cfg.is_module_enabled("alice", "feeds") is True
        assert cfg.is_module_enabled("alice", "health") is True

    def test_unknown_module_returns_false(self):
        cfg = Config()
        assert cfg.is_module_enabled("alice", "definitely_not_a_module") is False
