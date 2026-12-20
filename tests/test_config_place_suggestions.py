"""``[location.place_suggestions]``: mapping, defaults, clamping and the URL rule."""

from __future__ import annotations

import logging
import textwrap

import pytest

from istota.config import (
    Config,
    LocationReceiverConfig,
    PlaceSuggestionsConfig,
    config_from_document,
    load_config,
)
from istota.config_mapper import collect_problems


def _load(tmp_path, body: str) -> Config:
    cfg = tmp_path / "config.toml"
    cfg.write_text(textwrap.dedent(body))
    return load_config(cfg)


def _load_with_problems(tmp_path, body: str) -> tuple[Config, list[dict]]:
    cfg = tmp_path / "config.toml"
    cfg.write_text(textwrap.dedent(body))
    with collect_problems() as problems:
        config = load_config(cfg)
    return config, problems


class TestDefaults:
    def test_the_documented_defaults(self):
        ps = Config().location.place_suggestions
        assert ps.enabled is True
        assert ps.overpass_url == "https://overpass-api.de/api/interpreter"
        assert ps.user_agent_contact == ""
        assert ps.lookback_days == 14
        assert ps.min_dwell_minutes == 10
        assert ps.search_radius_m == 120
        assert ps.max_requests_per_pass == 30
        assert ps.request_interval_seconds == 2.0
        assert ps.cell_ttl_days == 90

    def test_an_absent_table_keeps_the_defaults(self, tmp_path):
        config, problems = _load_with_problems(tmp_path, "[location]\nenabled = true\n")
        assert config.location.place_suggestions == PlaceSuggestionsConfig()
        assert problems == []

    def test_a_bare_header_keeps_the_defaults(self, tmp_path):
        config = _load(tmp_path, "[location.place_suggestions]\n")
        assert config.location.place_suggestions == PlaceSuggestionsConfig()

    def test_the_field_is_not_shared_between_instances(self):
        assert LocationReceiverConfig().place_suggestions is not LocationReceiverConfig().place_suggestions


class TestParse:
    def test_every_field_maps(self, tmp_path):
        config, problems = _load_with_problems(tmp_path, """
            [location.place_suggestions]
            enabled = false
            overpass_url = "http://overpass.internal:12345/api/interpreter"
            user_agent_contact = "ops@example.test"
            lookback_days = 30
            min_dwell_minutes = 20
            search_radius_m = 200
            max_requests_per_pass = 100
            request_interval_seconds = 1.5
            cell_ttl_days = 30
        """)
        assert problems == []
        assert config.location.place_suggestions == PlaceSuggestionsConfig(
            enabled=False,
            overpass_url="http://overpass.internal:12345/api/interpreter",
            user_agent_contact="ops@example.test",
            lookback_days=30,
            min_dwell_minutes=20,
            search_radius_m=200,
            max_requests_per_pass=100,
            request_interval_seconds=1.5,
            cell_ttl_days=30,
        )

    def test_config_from_document_agrees(self):
        config = config_from_document({"location": {"place_suggestions": {"search_radius_m": 90}}})
        assert config.location.place_suggestions.search_radius_m == 90


class TestClamping:
    @pytest.mark.parametrize("key, raw, expected", [
        ("lookback_days", 0, 1),
        ("lookback_days", 400, 60),
        ("min_dwell_minutes", 1, 5),
        ("min_dwell_minutes", 1000, 240),
        ("search_radius_m", 10, 30),
        ("search_radius_m", 900, 250),
        ("max_requests_per_pass", 0, 1),
        ("max_requests_per_pass", 5000, 200),
        ("request_interval_seconds", 0.1, 1.0),
        ("cell_ttl_days", 1, 7),
        ("cell_ttl_days", 1000, 365),
    ])
    def test_out_of_range_is_clamped_with_a_warning(self, tmp_path, caplog, key, raw, expected):
        with caplog.at_level(logging.WARNING):
            config, problems = _load_with_problems(
                tmp_path, f"[location.place_suggestions]\n{key} = {raw}\n",
            )
        assert getattr(config.location.place_suggestions, key) == expected
        assert [(p["kind"], p["path"]) for p in problems] == [
            ("discarded", ("location", "place_suggestions", key)),
        ]
        assert any(r.levelno == logging.WARNING for r in caplog.records)

    def test_a_value_at_a_bound_is_kept(self, tmp_path):
        config, problems = _load_with_problems(tmp_path, """
            [location.place_suggestions]
            lookback_days = 60
            search_radius_m = 30
            request_interval_seconds = 1.0
        """)
        ps = config.location.place_suggestions
        assert (ps.lookback_days, ps.search_radius_m, ps.request_interval_seconds) == (60, 30, 1.0)
        assert problems == []


class TestTheUrlRule:
    @pytest.mark.parametrize("url", [
        "ftp://overpass.test/api/interpreter",
        "overpass.test/api/interpreter",
        "https://",
        "",
        "https://[::1",
        "https://overpass.test/api\\n",
        "https://overpass.test/a\\tb",
    ])
    def test_a_bad_url_turns_the_feature_off_with_a_warning(self, tmp_path, caplog, url):
        with caplog.at_level(logging.WARNING):
            config, problems = _load_with_problems(
                tmp_path, f'[location.place_suggestions]\noverpass_url = "{url}"\n',
            )
        assert config.location.place_suggestions.enabled is False
        assert [(p["kind"], p["path"]) for p in problems] == [
            ("discarded", ("location", "place_suggestions", "overpass_url")),
        ]
        assert any(r.levelno == logging.WARNING for r in caplog.records)

    def test_the_warning_names_the_key_and_not_the_value(self, tmp_path, caplog):
        with caplog.at_level(logging.WARNING):
            _load(tmp_path, '[location.place_suggestions]\noverpass_url = "ftp://user:hunter2@host.test/"\n')
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "overpass_url" in text
        assert "hunter2" not in text

    def test_a_private_address_is_allowed(self, tmp_path):
        config, problems = _load_with_problems(
            tmp_path, '[location.place_suggestions]\noverpass_url = "http://10.0.0.7:8080/api/interpreter"\n',
        )
        assert config.location.place_suggestions.enabled is True
        assert problems == []

    def test_a_non_ascii_contact_is_dropped_and_the_feature_stays_on(self, tmp_path):
        config, problems = _load_with_problems(
            tmp_path, '[location.place_suggestions]\nuser_agent_contact = "j\u00f6rg@example.org"\n',
        )
        ps = config.location.place_suggestions
        assert ps.enabled is True
        assert ps.user_agent_contact == ""
        assert [(p["kind"], p["path"]) for p in problems] == [
            ("discarded", ("location", "place_suggestions", "user_agent_contact")),
        ]

    def test_config_from_document_turns_it_off_too(self):
        config = config_from_document({"location": {"place_suggestions": {"overpass_url": "gopher://x"}}})
        assert config.location.place_suggestions.enabled is False
