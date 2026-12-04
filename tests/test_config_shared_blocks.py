"""Tests for [[briefings.shared_blocks]] config parsing + canonical defaults."""

import pytest
import tomli_w

from istota.config import (
    DEFAULT_SHARED_BLOCKS,
    BriefingSharedBlock,
    _parse_shared_block_specs,
    load_config,
)
from istota.config_mapper import collect_problems


class TestParseSharedBlockSpecs:
    def test_parses_full_block(self):
        entries = [{
            "name": "world-headlines",
            "cron": "0 6 * * *",
            "title": "🌍 World",
            "directive": "Do it.",
            "render_mode": "synthesis",
            "enabled": True,
            "sources": [{"kind": "browse", "config": {"preset": "ap"}}],
        }]
        blocks = _parse_shared_block_specs(entries)
        assert len(blocks) == 1
        b = blocks[0]
        assert isinstance(b, BriefingSharedBlock)
        assert b.name == "world-headlines"
        assert b.cron == "0 6 * * *"
        assert b.sources[0]["kind"] == "browse"

    def test_skips_entry_missing_name(self):
        blocks = _parse_shared_block_specs([{"cron": "0 6 * * *"}])
        assert blocks == []

    def test_skips_entry_missing_cron(self):
        blocks = _parse_shared_block_specs([{"name": "x"}])
        assert blocks == []

    def test_empty_directive_becomes_none(self):
        blocks = _parse_shared_block_specs([
            {"name": "x", "cron": "* * * * *", "directive": ""},
        ])
        assert blocks[0].directive is None

    def test_trusted_parses(self):
        blocks = _parse_shared_block_specs([
            {"name": "x", "cron": "* * * * *", "trusted": True},
            {"name": "y", "cron": "* * * * *"},
        ])
        assert blocks[0].trusted is True
        assert blocks[1].trusted is False


class TestSharedBlockCron:
    """ISSUE-1089: a non-agent entry's cron was checked for presence only, seeded
    as written, and raised out of `check_shared_blocks` on every tick."""

    @pytest.mark.parametrize("cron", ["0 6 * *", "every morning", "0 0 31 2 *"])
    def test_an_entry_whose_cron_cannot_run_is_discarded_and_reported(self, cron):
        with collect_problems() as problems:
            blocks = _parse_shared_block_specs([
                {"name": "aa-typo", "cron": cron},
                {"name": "hl", "cron": "0 6 * * *"},
            ])
        assert [b.name for b in blocks] == ["hl"]
        assert [(p["kind"], p["path"]) for p in problems] == [
            ("discarded", ("briefings", "shared_blocks", "0")),
        ]

    def test_the_web_and_plan_validator_refuses_a_cron_that_never_fires(self):
        from istota.briefings.models import validate_shared_block_payload

        with pytest.raises(ValueError, match="cron"):
            validate_shared_block_payload({"name": "x", "cron": "0 0 31 2 *"})


class TestAgentRenderMode:
    PROMPT = "Read the front pages and write a linked digest."

    def test_agent_entry_with_a_prompt_and_no_sources_parses(self):
        blocks = _parse_shared_block_specs([
            {"name": "news", "cron": "50 5 * * *", "render_mode": "agent",
             "directive": self.PROMPT},
        ])
        assert [(b.name, b.render_mode, b.directive, b.sources, b.trusted) for b in blocks] == [
            ("news", "agent", self.PROMPT, [], False),
        ]

    @pytest.mark.parametrize("extra", [
        {"sources": [{"kind": "browse", "config": {"preset": "ap"}}]},
        {"trusted": True},
        {"directive": ""},
        {"directive": "   "},
    ])
    def test_agent_entry_breaking_the_rules_is_discarded(self, extra):
        entry = {"name": "news", "cron": "50 5 * * *", "render_mode": "agent",
                 "directive": self.PROMPT, **extra}
        with collect_problems() as problems:
            blocks = _parse_shared_block_specs([entry, {"name": "ok", "cron": "0 6 * * *"}])
        assert [b.name for b in blocks] == ["ok"]
        assert [(p["kind"], p["path"]) for p in problems] == [
            ("discarded", ("briefings", "shared_blocks", "0")),
        ]

    def test_seeded_agent_block_survives_load(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(tomli_w.dumps({
            "briefings": {"shared_blocks": [
                {"name": "news", "cron": "50 5 * * *", "render_mode": "agent",
                 "directive": self.PROMPT},
            ]},
        }))
        config = load_config(p)
        assert [(b.name, b.render_mode) for b in config.briefings.shared_blocks] == [
            ("news", "agent"),
        ]


class TestMarketsDefaultVerbatim:
    def test_markets_summary_structured_verbatim_trusted(self):
        mk = next(b for b in DEFAULT_SHARED_BLOCKS if b["name"] == "markets-summary")
        assert mk["render_mode"] == "structured"
        assert mk.get("trusted") is True
        assert not mk.get("directive")  # verbatim → no synthesis directive


class TestCanonicalDefaults:
    def test_default_set_present(self):
        names = {b["name"] for b in DEFAULT_SHARED_BLOCKS}
        assert "world-headlines" in names
        assert "markets-summary" in names

    def test_defaults_parse_cleanly(self):
        blocks = _parse_shared_block_specs(DEFAULT_SHARED_BLOCKS)
        assert len(blocks) == len(DEFAULT_SHARED_BLOCKS)


class TestLoadConfigSeeding:
    def test_absent_section_seeds_defaults(self, tmp_path):
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(tomli_w.dumps({"bot_name": "Istota"}))
        config = load_config(cfg_path)
        names = {b.name for b in config.briefings.shared_blocks}
        assert "world-headlines" in names
        assert "markets-summary" in names

    def test_explicit_section_replaces_defaults(self, tmp_path):
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(tomli_w.dumps({
            "briefings": {"shared_blocks": [
                {"name": "custom", "cron": "0 5 * * *",
                 "sources": [{"kind": "markets", "config": {}}]},
            ]},
        }))
        config = load_config(cfg_path)
        names = {b.name for b in config.briefings.shared_blocks}
        assert names == {"custom"}

    def test_explicit_empty_opts_out(self, tmp_path):
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(tomli_w.dumps({"briefings": {"shared_blocks": []}}))
        config = load_config(cfg_path)
        assert config.briefings.shared_blocks == []

    def test_shared_block_timezone_default_utc(self, tmp_path):
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(tomli_w.dumps({"bot_name": "Istota"}))
        config = load_config(cfg_path)
        assert config.briefings.shared_block_timezone == "UTC"

    def test_shared_block_timezone_parsed(self, tmp_path):
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(tomli_w.dumps({
            "briefings": {"shared_block_timezone": "America/Los_Angeles"},
        }))
        config = load_config(cfg_path)
        assert config.briefings.shared_block_timezone == "America/Los_Angeles"

    def test_max_browse_chars_default_and_override(self, tmp_path):
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(tomli_w.dumps({"bot_name": "Istota"}))
        assert load_config(cfg_path).briefings.max_browse_chars == 20000

        cfg_path.write_text(tomli_w.dumps({"briefings": {"max_browse_chars": 6000}}))
        assert load_config(cfg_path).briefings.max_browse_chars == 6000

    def test_newsletter_max_links_default_and_override(self, tmp_path):
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(tomli_w.dumps({"bot_name": "Istota"}))
        assert load_config(cfg_path).briefings.newsletter_max_links_per_source == 20

        cfg_path.write_text(tomli_w.dumps({
            "briefings": {"newsletter_max_links_per_source": 5},
        }))
        assert load_config(cfg_path).briefings.newsletter_max_links_per_source == 5

    def test_briefing_email_html_parsed_from_user_block(self, tmp_path):
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(tomli_w.dumps({
            "users": {"alice": {"briefing_email_html": False}, "bob": {}},
        }))
        config = load_config(cfg_path)
        assert config.briefing_email_html_for("alice") is False
        assert config.briefing_email_html_for("bob") is True


class TestApplySharedBlocksOverlay:
    def _base_config(self, tmp_path):
        from istota import db
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(tomli_w.dumps({
            "db_path": str(tmp_path / "istota.db"),
            "briefings": {"shared_blocks": [
                {"name": "world-headlines", "cron": "0 6 * * *", "title": "TOML",
                 "sources": [{"kind": "browse", "config": {}}]},
            ]},
        }))
        db.init_db(tmp_path / "istota.db")
        return cfg_path

    def test_db_wins_by_name(self, tmp_path):
        from istota import db
        cfg_path = self._base_config(tmp_path)
        with db.get_db(tmp_path / "istota.db") as conn:
            db.upsert_shared_block_config(
                conn, name="world-headlines", cron="0 9 * * *", title="DB wins",
                trusted=True,
            )
        config = load_config(cfg_path)
        wh = next(b for b in config.briefings.shared_blocks if b.name == "world-headlines")
        assert wh.title == "DB wins"
        assert wh.cron == "0 9 * * *"
        assert wh.trusted is True

    def test_db_only_row_appended(self, tmp_path):
        from istota import db
        cfg_path = self._base_config(tmp_path)
        with db.get_db(tmp_path / "istota.db") as conn:
            db.upsert_shared_block_config(conn, name="extra", cron="0 8 * * *")
        config = load_config(cfg_path)
        names = {b.name for b in config.briefings.shared_blocks}
        assert names == {"world-headlines", "extra"}

    def test_disabled_row_overlays_but_muted(self, tmp_path):
        from istota import db
        cfg_path = self._base_config(tmp_path)
        with db.get_db(tmp_path / "istota.db") as conn:
            db.upsert_shared_block_config(
                conn, name="world-headlines", cron="0 6 * * *", enabled=False,
            )
        config = load_config(cfg_path)
        wh = next(b for b in config.briefings.shared_blocks if b.name == "world-headlines")
        assert wh.enabled is False  # present-but-muted

    def test_no_db_rows_keeps_config(self, tmp_path):
        cfg_path = self._base_config(tmp_path)
        config = load_config(cfg_path)
        wh = next(b for b in config.briefings.shared_blocks if b.name == "world-headlines")
        assert wh.title == "TOML"  # overlay is a no-op when no DB rows
