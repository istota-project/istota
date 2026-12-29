"""Configuration loading for istota.config module."""

import dataclasses
import logging
from pathlib import Path

import pytest

from istota.config import (
    devbox_container_backend,
    BriefingConfig,
    ChannelSleepCycleConfig,
    Config,
    DeveloperConfig,
    EmailConfig,
    MemorySearchConfig,
    NextcloudConfig,
    ResourceConfig,
    SiteConfig,
    SleepCycleConfig,
    UserConfig,
    VpnConfig,
    load_config,
)
from istota.sandbox.vpn_route import Place


class TestConfigDefaults:
    def test_default_db_path(self):
        cfg = Config()
        assert cfg.db_path == Path("data/istota.db")

    def test_default_nextcloud_config(self):
        cfg = Config()
        assert cfg.nextcloud.url == ""
        assert cfg.nextcloud.username == ""
        assert cfg.nextcloud.app_password == ""

    def test_web_chat_allows_weba_by_default(self):
        assert "weba" in Config().web.chat.attachment_extensions

    def test_loaded_web_chat_list_naming_webm_also_allows_weba(self, tmp_path):
        """ISSUE-830: the recorder's webm audio is named `.weba` now."""
        path = tmp_path / "config.toml"
        path.write_text('[web.chat]\nattachment_extensions = ["pdf", "webm"]\n')
        assert load_config(path).web.chat.attachment_extensions == ["pdf", "webm", "weba"]

    def test_loaded_web_chat_list_without_webm_is_left_alone(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text('[web.chat]\nattachment_extensions = ["pdf"]\n')
        assert load_config(path).web.chat.attachment_extensions == ["pdf"]

    def test_default_talk_config(self):
        cfg = Config()
        assert cfg.talk.enabled is True
        assert cfg.talk.bot_username == "istota"

    def test_default_email_config(self):
        cfg = Config()
        assert cfg.email.enabled is False
        assert cfg.email.imap_host == ""
        assert cfg.email.imap_port == 993
        assert cfg.email.smtp_port == 587
        assert cfg.email.poll_folder == "INBOX"

    def test_default_conversation_config(self):
        cfg = Config()
        assert cfg.conversation.enabled is True
        assert cfg.conversation.lookback_count == 25
        assert cfg.conversation.selection_timeout == 30.0
        assert cfg.conversation.skip_selection_threshold == 3

    def test_default_scheduler_config(self):
        cfg = Config()
        # 5, not 2. The dataclass said 2 and the loader's own `.get()` said 5,
        # so the value depended on whether a `[scheduler]` header was present.
        # Every generator, the example config and `istota setup` write 5, so
        # that is what deployments actually run and what the single default is
        # now. See tests/test_config_mapper.py::TestOneDefaultPerField.
        assert cfg.scheduler.poll_interval == 5
        assert cfg.scheduler.dispatch_interval == 0.5
        assert cfg.scheduler.email_poll_interval == 60
        assert cfg.scheduler.talk_poll_interval == 10
        assert cfg.scheduler.talk_poll_timeout == 30
        assert cfg.scheduler.progress_updates is True
        assert cfg.scheduler.task_timeout_minutes == 30
        assert cfg.scheduler.task_retention_days == 7
        assert cfg.scheduler.worker_idle_timeout == 10
        assert cfg.scheduler.worker_idle_poll_interval == 0.5

    def test_default_logging_config(self):
        cfg = Config()
        assert cfg.logging.level == "INFO"
        assert cfg.logging.output == "console"
        assert cfg.logging.file == ""
        assert cfg.logging.rotate is True
        assert cfg.logging.max_size_mb == 10
        assert cfg.logging.backup_count == 5

    def test_default_no_users(self):
        cfg = Config()
        assert cfg.users == {}

    def test_has_workspace_false_by_default(self):
        cfg = Config()
        assert cfg.workspace_path is None
        assert cfg.workspace_mount_path is None
        assert cfg.has_workspace is False

    def test_default_bot_name(self):
        cfg = Config()
        assert cfg.bot_name == "Istota"
        assert cfg.bot_dir_name == "istota"

    def test_bot_dir_name_with_spaces(self):
        cfg = Config(bot_name="Mister Jones")
        assert cfg.bot_dir_name == "mister_jones"

    def test_bot_dir_name_with_special_chars(self):
        cfg = Config(bot_name="My Bot!")
        assert cfg.bot_dir_name == "my_bot"

    def test_bot_dir_name_fallback(self):
        cfg = Config(bot_name="!!!")
        assert cfg.bot_dir_name == "istota"

    def test_bot_dir_name_strips_unicode(self):
        cfg = Config(bot_name="Café Bot")
        assert cfg.bot_dir_name == "caf_bot"

    def test_bot_dir_name_preserves_hyphens(self):
        cfg = Config(bot_name="My-Bot 2")
        assert cfg.bot_dir_name == "my-bot_2"

    def test_default_custom_system_prompt(self):
        cfg = Config()
        assert cfg.brain.custom_system_prompt is False


class TestConfigLoading:
    def test_load_missing_file_returns_defaults(self, tmp_path):
        cfg = load_config(tmp_path / "nonexistent.toml")
        assert cfg.db_path == Path("data/istota.db")
        assert cfg.users == {}

    def test_load_minimal_config(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('db_path = "mydb.sqlite"\n')
        cfg = load_config(p)
        assert cfg.db_path == Path("mydb.sqlite")

    def test_load_module_data_dir_and_backup_knobs(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            'module_data_dir = "/srv/local/modules"\n\n'
            "[scheduler]\n"
            "main_loop_read_timeout_ms = 1500\n"
            "db_backup_enabled = false\n"
            "db_backup_interval = 43200\n"
            'db_backup_dir = "/srv/backups"\n'
        )
        cfg = load_config(p)
        assert cfg.module_data_dir == Path("/srv/local/modules")
        assert cfg.scheduler.main_loop_read_timeout_ms == 1500
        assert cfg.scheduler.db_backup_enabled is False
        assert cfg.scheduler.db_backup_interval == 43200
        assert cfg.scheduler.db_backup_dir == "/srv/backups"

    def test_module_data_dir_defaults_none(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('db_path = "d.sqlite"\n')
        cfg = load_config(p)
        assert cfg.module_data_dir is None
        # derives alongside the framework DB
        assert cfg.module_db_path("alice", "feeds") == (
            Path("d.sqlite").resolve().parent / "modules" / "alice" / "feeds.db"
        )

    def test_stale_skills_block_warns_not_fails(self, tmp_path, caplog):
        # The [skills] section is obsolete (single-axis selection has no knobs).
        # A stale block must keep loading, with a warning — never raise.
        import logging

        p = tmp_path / "config.toml"
        p.write_text(
            'db_path = "test.db"\n\n'
            "[skills]\n"
            "progressive_disclosure = false\n"
            "auto_lazy_threshold_chars = 4000\n"
        )
        with caplog.at_level(logging.WARNING):
            cfg = load_config(p)
        assert cfg.db_path == Path("test.db")
        assert not hasattr(cfg, "skills")
        assert any("[skills] block" in r.message for r in caplog.records)

    def test_load_custom_system_prompt_true(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('[brain]\ncustom_system_prompt = true\n')
        cfg = load_config(p)
        assert cfg.brain.custom_system_prompt is True

    def test_load_custom_system_prompt_default(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('db_path = "test.db"\n')
        cfg = load_config(p)
        assert cfg.brain.custom_system_prompt is False

    def test_load_nextcloud_section(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            'workspace_path = "/srv/mount/nextcloud/content"\n'
            '[nextcloud]\n'
            'url = "https://cloud.example.com"\n'
            'username = "bot"\n'
            'app_password = "secret123"\n'
        )
        cfg = load_config(p)
        assert cfg.nextcloud.url == "https://cloud.example.com"
        assert cfg.nextcloud.username == "bot"
        assert cfg.nextcloud.app_password == "secret123"

    def test_load_talk_section(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            '[talk]\n'
            'enabled = false\n'
            'bot_username = "mybot"\n'
        )
        cfg = load_config(p)
        assert cfg.talk.enabled is False
        assert cfg.talk.bot_username == "mybot"

    def test_load_email_section(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            '[email]\n'
            'enabled = true\n'
            'imap_host = "imap.example.com"\n'
            'imap_port = 993\n'
            'imap_user = "user@example.com"\n'
            'imap_password = "pass"\n'
            'smtp_host = "smtp.example.com"\n'
            'smtp_port = 465\n'
            'smtp_user = "smtpuser"\n'
            'smtp_password = "smtppass"\n'
            'poll_folder = "INBOX"\n'
            'bot_email = "bot@example.com"\n'
        )
        cfg = load_config(p)
        assert cfg.email.enabled is True
        assert cfg.email.imap_host == "imap.example.com"
        assert cfg.email.smtp_host == "smtp.example.com"
        assert cfg.email.smtp_port == 465
        assert cfg.email.smtp_user == "smtpuser"
        assert cfg.email.smtp_password == "smtppass"
        assert cfg.email.bot_email == "bot@example.com"

    def test_load_conversation_section(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            '[conversation]\n'
            'enabled = false\n'
            'lookback_count = 20\n'
            'selection_timeout = 15.0\n'
            'skip_selection_threshold = 5\n'
        )
        cfg = load_config(p)
        assert cfg.conversation.enabled is False
        assert cfg.conversation.lookback_count == 20
        assert cfg.conversation.selection_timeout == 15.0
        assert cfg.conversation.skip_selection_threshold == 5

    def test_load_scheduler_section(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            '[scheduler]\n'
            'poll_interval = 10\n'
            'dispatch_interval = 0.25\n'
            'email_poll_interval = 120\n'
            'talk_poll_interval = 5\n'
            'progress_updates = false\n'
            'event_log_enabled = false\n'
            'task_timeout_minutes = 60\n'
            'confirmation_timeout_minutes = 60\n'
            'task_retention_days = 14\n'
            'email_retention_days = 30\n'
            'worker_idle_timeout = 20\n'
            'worker_idle_poll_interval = 1.5\n'
            'host_pressure_enabled = false\n'
            'host_pressure_breadcrumb_interval_seconds = 60\n'
        )
        cfg = load_config(p)
        assert cfg.scheduler.poll_interval == 10
        assert cfg.scheduler.dispatch_interval == 0.25
        assert cfg.scheduler.email_poll_interval == 120
        assert cfg.scheduler.talk_poll_interval == 5
        assert cfg.scheduler.progress_updates is False
        assert cfg.scheduler.event_log_enabled is False
        assert cfg.scheduler.task_timeout_minutes == 60
        assert cfg.scheduler.confirmation_timeout_minutes == 60
        assert cfg.scheduler.task_retention_days == 14
        assert cfg.scheduler.email_retention_days == 30
        assert cfg.scheduler.worker_idle_timeout == 20
        assert cfg.scheduler.worker_idle_poll_interval == 1.5
        assert cfg.scheduler.host_pressure_enabled is False
        assert cfg.scheduler.host_pressure_breadcrumb_interval_seconds == 60

    def test_load_logging_section(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            '[logging]\n'
            'level = "DEBUG"\n'
            'output = "both"\n'
            'file = "/var/log/istota.log"\n'
            'rotate = false\n'
            'max_size_mb = 50\n'
            'backup_count = 10\n'
        )
        cfg = load_config(p)
        assert cfg.logging.level == "DEBUG"
        assert cfg.logging.output == "both"
        assert cfg.logging.file == "/var/log/istota.log"
        assert cfg.logging.rotate is False
        assert cfg.logging.max_size_mb == 50
        assert cfg.logging.backup_count == 10

    def test_briefing_defaults_section_ignored(self, tmp_path):
        # [briefing_defaults] is retired (retire-legacy-briefing-components).
        # A stale section in TOML no longer parses into any config field.
        from istota import config as config_mod

        p = tmp_path / "config.toml"
        p.write_text(
            '[briefing_defaults.markets]\n'
            'futures = ["ES=F", "NQ=F"]\n'
        )
        cfg = load_config(p)
        assert not hasattr(cfg, "briefing_defaults")
        assert not hasattr(config_mod, "BriefingDefaultsConfig")

    def test_moneyman_section_ignored(self, tmp_path):
        from istota import config as config_mod

        p = tmp_path / "config.toml"
        p.write_text(
            '[moneyman]\n'
            'api_url = "http://localhost:8090"\n'
        )
        cfg = load_config(p)
        assert not hasattr(cfg, "moneyman")
        assert not hasattr(config_mod, "MoneymanConfig")

    def test_parse_default_briefings_section(self, tmp_path):
        p = tmp_path / "config.toml"
        # The default db_path is relative to the cwd; a database there makes
        # load_config refuse un-migrated default_briefings.
        p.write_text(
            f'db_path = "{tmp_path / "absent.db"}"\n'
            '\n'
            '[[default_briefings]]\n'
            'name = "Daily"\n'
            'cron = "0 7 * * *"\n'
            'output = "talk"\n'
            '\n'
            '[[default_briefings.blocks]]\n'
            'title = "News"\n'
            '\n'
            '[[default_briefings.blocks.sources]]\n'
            'kind = "rss"\n'
        )
        cfg = load_config(p)
        assert len(cfg.default_briefings) == 1
        d = cfg.default_briefings[0]
        assert d.name == "Daily"
        assert d.cron == "0 7 * * *"
        assert d.output == "talk"
        assert d.blocks[0]["title"] == "News"

    def test_default_briefings_are_migration_inputs_only(self, tmp_path):
        db_file = tmp_path / "istota.db"
        from istota import db as _db
        _db.init_db(db_file)
        p = tmp_path / "config.toml"
        p.write_text(
            f'db_path = "{db_file}"\n'
            '\n'
            '[[default_briefings]]\n'
            'name = "Daily"\n'
            'cron = "0 7 * * *"\n'
            '\n'
            '[users.alice]\n'
            'display_name = "Alice"\n'
        )
        cfg = load_config(p)
        names = [b.name for b in cfg.users["alice"].briefings]
        assert names == []

    def test_toml_components_authoring_ignored(self, tmp_path):
        # Legacy `[[briefings]] [briefings.components]` authoring is dropped;
        # a stray components key is ignored (blocks-only content model).
        p = tmp_path / "config.toml"
        p.write_text(
            '[users.alice]\n'
            'display_name = "Alice"\n'
            '\n'
            '[[users.alice.briefings]]\n'
            'name = "morning"\n'
            'cron = "0 7 * * *"\n'
            'output = "talk"\n'
            '\n'
            '[users.alice.briefings.components]\n'
            'calendar = true\n'
        )
        cfg = load_config(p)
        briefings = cfg.users["alice"].legacy_briefing_seeds
        assert len(briefings) == 1
        assert briefings[0].name == "morning"
        assert briefings[0].components == {}

    def test_load_users_section(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            '[users.alice]\n'
            'display_name = "Alice Smith"\n'
            'email_addresses = ["alice@example.com", "alice@work.com"]\n'
            'timezone = "America/New_York"\n'
        )
        cfg = load_config(p)
        assert "alice" in cfg.users
        alice = cfg.users["alice"]
        assert alice.display_name == "Alice Smith"
        assert alice.email_addresses == ["alice@example.com", "alice@work.com"]
        assert alice.timezone == "America/New_York"
        assert alice.briefings == []

    def test_load_users_reminders_file_backward_compat(self, tmp_path):
        """Legacy reminders_file string is auto-migrated to a resource."""
        p = tmp_path / "config.toml"
        p.write_text(
            '[users.alice]\n'
            'display_name = "Alice"\n'
            'reminders_file = "/alice/REMINDERS.md"\n'
        )
        cfg = load_config(p)
        alice = cfg.users["alice"]
        reminder_resources = [r for r in alice.resources if r.type == "reminders_file"]
        assert len(reminder_resources) == 1
        assert reminder_resources[0].path == "/alice/REMINDERS.md"
        assert reminder_resources[0].name == "Reminders"

    def test_load_users_with_briefings(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            '[users.bob]\n'
            'display_name = "Bob"\n'
            'timezone = "Europe/Berlin"\n'
            '\n'
            '[[users.bob.briefings]]\n'
            'name = "morning"\n'
            'cron = "0 7 * * *"\n'
            'conversation_token = "room1"\n'
            'output = "both"\n'
            '\n'
            '[users.bob.briefings.components]\n'
            'calendar = true\n'
            'todos = true\n'
            '\n'
            '[[users.bob.briefings]]\n'
            'name = "evening"\n'
            'cron = "0 18 * * *"\n'
        )
        cfg = load_config(p)
        bob = cfg.users["bob"]
        # Retired input: parsed as one-time import seeds, never scheduled from here.
        assert bob.briefings == []
        assert len(bob.legacy_briefing_seeds) == 2
        morning = bob.legacy_briefing_seeds[0]
        assert morning.name == "morning"
        assert morning.cron == "0 7 * * *"
        assert morning.conversation_token == "room1"
        assert morning.output == "both"
        # TOML component authoring is retired — the stray section is ignored.
        assert morning.components == {}
        evening = bob.legacy_briefing_seeds[1]
        assert evening.name == "evening"
        assert evening.cron == "0 18 * * *"
        assert evening.conversation_token == ""
        assert evening.output == "talk"
        assert evening.components == {}

    def test_pre_split_nextcloud_mount_populates_workspace_and_stays_a_mount(
        self, tmp_path, caplog,
    ):
        p = tmp_path / "config.toml"
        p.write_text(
            'nextcloud_mount_path = "/srv/mount/nextcloud/content"\n'
            '[nextcloud]\n'
            'url = "https://cloud.example.com"\n'
        )
        with caplog.at_level(logging.WARNING, logger="istota.config"):
            cfg = load_config(p)
        mount = Path("/srv/mount/nextcloud/content")
        assert cfg.workspace_mount_path == mount
        assert cfg.workspace_path == mount
        assert any(
            "nextcloud_mount_path now means the mountpoint only"
            in record.getMessage()
            for record in caplog.records
        )

    def test_pre_split_standalone_mount_becomes_workspace_only(
        self, tmp_path, caplog,
    ):
        p = tmp_path / "config.toml"
        p.write_text('nextcloud_mount_path = "/srv/app/istota/workspace"\n')
        with caplog.at_level(logging.WARNING, logger="istota.config"):
            cfg = load_config(p)
        assert cfg.workspace_path == Path("/srv/app/istota/workspace")
        assert cfg.workspace_mount_path is None
        assert any(
            "nextcloud_mount_path now means the mountpoint only"
            in record.getMessage()
            for record in caplog.records
        )

    def test_workspace_mount_path_is_a_mount_without_a_nextcloud_url(
        self, tmp_path, caplog,
    ):
        # The host-folder shape: a real mount and no Nextcloud. Only the old
        # spelling gets the pre-split reading, which would drop the mount here.
        p = tmp_path / "config.toml"
        p.write_text('workspace_mount_path = "/mnt/shared"\n')
        with caplog.at_level(logging.WARNING, logger="istota.config"):
            cfg = load_config(p)
        assert cfg.workspace_mount_path == Path("/mnt/shared")
        assert cfg.workspace_path == Path("/mnt/shared")
        assert cfg.storage_is_nextcloud is False
        assert not any("nextcloud_mount_path" in r.getMessage() for r in caplog.records)

    def test_old_mount_key_is_read_as_the_new_one(self, tmp_path, caplog):
        p = tmp_path / "config.toml"
        p.write_text(
            'workspace_path = "/mnt/shared"\n'
            'nextcloud_mount_path = "/mnt/shared"\n'
        )
        with caplog.at_level(logging.WARNING, logger="istota.config"):
            cfg = load_config(p)
        assert cfg.workspace_mount_path == Path("/mnt/shared")
        messages = [r.getMessage() for r in caplog.records]
        assert any("renamed to workspace_mount_path" in m for m in messages)
        assert not any("unrecognised" in m for m in messages)

    def test_the_rename_is_a_warning_and_a_redundant_old_key_is_retired(self, tmp_path):
        """The config editor offers to unset a retired key. Unsetting the only
        mount path would turn a Nextcloud mount into a local workspace, so the
        bare rename is a warning; beside the new key the old one is redundant."""
        from istota.config_mapper import collect_problems

        p = tmp_path / "config.toml"
        kinds = {}
        for name, text in (
            ("alone", 'workspace_path = "/mnt/shared"\nnextcloud_mount_path = "/mnt/shared"\n'),
            ("both", 'workspace_path = "/mnt/shared"\nworkspace_mount_path = "/mnt/shared"\n'
                     'nextcloud_mount_path = "/mnt/shared"\n'),
        ):
            p.write_text(text)
            with collect_problems() as problems:
                load_config(p)
            kinds[name] = [q["kind"] for q in problems if q["path"] == ("nextcloud_mount_path",)]
        assert kinds == {"alone": ["warning"], "both": ["retired"]}

    def test_both_mount_keys_with_the_same_path_load(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            'workspace_path = "/mnt/shared"\n'
            'workspace_mount_path = "/mnt/shared"\n'
            'nextcloud_mount_path = "/mnt/shared/"\n'
        )
        cfg = load_config(p)
        assert cfg.workspace_mount_path == Path("/mnt/shared")

    def test_both_mount_keys_with_different_paths_are_refused(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            'workspace_path = "/mnt/shared"\n'
            'workspace_mount_path = "/mnt/shared"\n'
            'nextcloud_mount_path = "/srv/mount/nextcloud/content"\n'
        )
        with pytest.raises(ValueError, match="workspace_mount_path.*nextcloud_mount_path"):
            load_config(p)

    def test_nextcloud_url_without_a_workspace_is_refused(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('[nextcloud]\nurl = "https://cloud.example.com"\n')
        with pytest.raises(ValueError, match="workspace_path"):
            load_config(p)

    def test_new_workspace_field_suppresses_mount_migration(self, tmp_path, caplog):
        p = tmp_path / "config.toml"
        p.write_text(
            'workspace_path = "/srv/app/istota/workspace"\n'
            'nextcloud_mount_path = "/mnt/nextcloud"\n'
        )
        with caplog.at_level(logging.WARNING, logger="istota.config"):
            cfg = load_config(p)
        assert cfg.workspace_path == Path("/srv/app/istota/workspace")
        assert cfg.workspace_mount_path == Path("/mnt/nextcloud")
        assert not any(
            "nextcloud_mount_path now means the mountpoint only"
            in record.getMessage()
            for record in caplog.records
        )

    def test_module_data_dir_distinguishes_workspace_from_mount(self, tmp_path):
        workspace = tmp_path / "workspace"
        p = tmp_path / "config.toml"
        p.write_text(
            f'nextcloud_mount_path = "{workspace}"\n'
            f'module_data_dir = "{workspace / "modules"}"\n'
        )
        standalone = load_config(p)
        assert standalone.module_db_root() == (workspace / "modules").resolve()

        mounted = Config(
            workspace_path=workspace,
            workspace_mount_path=workspace,
            module_data_dir=workspace / "modules",
        )
        with pytest.raises(ValueError, match="under workspace_mount_path"):
            mounted.module_db_root()

    def test_load_skills_dir(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('skills_dir = "/opt/istota/skills"\n')
        cfg = load_config(p)
        assert cfg.skills_dir == Path("/opt/istota/skills")

    def test_load_security_skill_proxy(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            '[security]\n'
            'skill_proxy_enabled = true\n'
            'skill_proxy_timeout = 120\n'
        )
        cfg = load_config(p)
        assert cfg.security.skill_proxy_enabled is True
        assert cfg.security.skill_proxy_timeout == 120

    def test_load_security_skill_proxy_defaults(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('[security]\nsandbox_enabled = true\n')
        cfg = load_config(p)
        assert cfg.security.skill_proxy_enabled is True
        assert cfg.security.skill_proxy_timeout == 300

    def test_load_security_per_skill_proxy_timeouts(self, tmp_path):
        """A sub-table, so an operator adds one skill without restating the
        others. It has to survive the loader for the review's own ceiling to be
        reachable from a config file at all (ISSUE-448)."""
        p = tmp_path / "config.toml"
        p.write_text(
            '[security]\n'
            'skill_proxy_timeout = 300\n'
            '\n'
            '[security.skill_proxy_timeouts]\n'
            'code_review = 540\n'
            'browse = 90\n'
        )
        cfg = load_config(p)
        assert cfg.security.skill_proxy_timeout == 300
        assert cfg.security.skill_proxy_timeouts == {
            "code_review": 540, "browse": 90,
        }

    def test_the_per_skill_map_ships_empty(self, tmp_path):
        """The shipped `code_review` ceiling is deliberately *not* here — a dict
        field replaces its default rather than merging, so an entry here would
        be dropped by any operator who wrote the table for another skill,
        reproducing ISSUE-448. It lives in `skill_proxy.DEFAULT_SKILL_TIMEOUTS`,
        which nothing in a config file can clobber."""
        p = tmp_path / "config.toml"
        p.write_text('[security]\nsandbox_enabled = true\n')
        cfg = load_config(p)
        assert cfg.security.skill_proxy_timeouts == {}

    def test_load_security_skill_client_wait(self, tmp_path):
        """ISSUE-450: the one bound in the timeout ladder nothing could raise.
        The field is the host-side truth — the proxy derives its ceiling from
        it and the sandboxed client reads it as ISTOTA_SKILL_CLIENT_WAIT."""
        p = tmp_path / "config.toml"
        p.write_text(
            '[security]\n'
            'skill_client_wait_seconds = 1200\n'
        )
        cfg = load_config(p)
        assert cfg.security.skill_client_wait_seconds == 1200

    def test_the_client_wait_defaults_to_what_the_client_ships(self, tmp_path):
        """600 on both sides: the dataclass default here and the client's own
        fallback must be the same number, or a deployment that configures
        nothing has a server ceiling derived from a wait the client isn't
        arming."""
        from istota.skill_client import SKILL_CLIENT_WAIT_SECONDS
        p = tmp_path / "config.toml"
        p.write_text('[security]\nsandbox_enabled = true\n')
        cfg = load_config(p)
        assert cfg.security.skill_client_wait_seconds == 600
        assert cfg.security.skill_client_wait_seconds == \
            SKILL_CLIENT_WAIT_SECONDS


class TestTheSandboxWithoutTheProxyWarning:
    """`sandbox_enabled` with `skill_proxy_enabled = false` is the one pairing
    where the sandbox is a real boundary and every configured credential rides
    past it in the environment: `_split_credential_env` only removes them under
    the proxy branch. The warning has to say that, because it is the silent half
    — the masked databases fail loudly on their own."""

    def test_the_pairing_names_the_credential_consequence(self, tmp_path, caplog):
        p = tmp_path / "config.toml"
        p.write_text(
            "[security]\n"
            "sandbox_enabled = true\n"
            "skill_proxy_enabled = false\n"
        )
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(p)
        pairing = [
            r.getMessage() for r in caplog.records
            if "sandbox_enabled with skill_proxy_enabled = false" in r.getMessage()
        ]
        assert pairing, [r.getMessage() for r in caplog.records]
        assert any("credential" in m for m in pairing), pairing

    def test_the_pairing_still_names_the_masked_databases(self, tmp_path, caplog):
        """Widening must not drop what was already there: an operator whose
        skill CLIs have stopped working needs the functional half too."""
        p = tmp_path / "config.toml"
        p.write_text(
            "[security]\n"
            "sandbox_enabled = true\n"
            "skill_proxy_enabled = false\n"
        )
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(p)
        # Scoped to the pairing message rather than to every record: `caplog`
        # collects whatever else `load_config` warned about, so an unscoped
        # substring search would pass on somebody else's warning.
        pairing = [
            r.getMessage() for r in caplog.records
            if "sandbox_enabled with skill_proxy_enabled = false" in r.getMessage()
        ]
        assert pairing, [r.getMessage() for r in caplog.records]
        assert any("masked out" in m for m in pairing), pairing

    def test_no_warning_when_the_proxy_is_on(self, tmp_path, caplog):
        """Keyed on the pairing prefix rather than on `skill_proxy_enabled =
        false`, which `doctor.check_skill_proxy` also emits and
        `_validate_forge_clis` routes into this same logger. Paired with a
        control: a bare negative assertion passes just as well when nothing was
        captured at all."""
        p = tmp_path / "config.toml"
        p.write_text("[security]\nsandbox_enabled = true\n")
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(p)
        assert not any(
            "sandbox_enabled with skill_proxy_enabled = false" in r.getMessage()
            for r in caplog.records
        )
        # Control: the same capture does see the pairing warning when it fires.
        caplog.clear()
        q = tmp_path / "warns.toml"
        q.write_text(
            "[security]\n"
            "sandbox_enabled = true\n"
            "skill_proxy_enabled = false\n"
        )
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(q)
        assert any(
            "sandbox_enabled with skill_proxy_enabled = false" in r.getMessage()
            for r in caplog.records
        )

    def test_no_warning_when_both_are_off(self, tmp_path, caplog):
        """The single-user install writes both switches off together. There is
        no boundary there for a credential to cross, so this shape is a trust
        decision rather than a defect and must stay silent."""
        p = tmp_path / "config.toml"
        p.write_text(
            "[security]\n"
            "sandbox_enabled = false\n"
            "skill_proxy_enabled = false\n"
        )
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(p)
        assert not any(
            "sandbox_enabled with skill_proxy_enabled" in r.getMessage()
            for r in caplog.records
        )


class TestTheReadOnlyPathThatWouldExposeTheControlTree:
    """`sandbox_ro_paths` is bound verbatim, and one broad entry has already
    cost this project every database once.

    `sandbox_ro_paths = ["/srv/app"]` was the shipped default, `db_path` and
    `module_data_dir` lived under it, and one read-only bind that mentioned no
    database exposed the framework DB, every module DB and the local backups.
    The masks were the fix for that. The task control tree has no mask behind
    it and cannot have one — the model has to be able to *read* its own
    directory — so the only thing standing between a broad entry and every
    task of every user's assembled prompt is that nobody writes one.

    An entry at or above `{temp_dir}/.control` binds the whole tree; an entry
    inside it binds part of one. Both are warned about, and only where a
    sandbox is asked for, since with no sandbox nothing is bound at all.
    """

    _MARKER = "would bind the task control tree"

    @pytest.fixture(autouse=True)
    def _clear_the_latch(self):
        """The warning is said once per process per entry, so a test that did
        not clear it would depend on whether an earlier one had already used
        the same path — and under xdist, on which worker it landed."""
        from istota.config import _RO_PATH_CONTROL_TREE_WARNED

        _RO_PATH_CONTROL_TREE_WARNED.clear()
        yield
        _RO_PATH_CONTROL_TREE_WARNED.clear()

    def _warnings(self, path, caplog):
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(path)
        return [
            r.getMessage() for r in caplog.records if self._MARKER in r.getMessage()
        ]

    def test_an_entry_above_the_control_root_is_named(self, tmp_path, caplog):
        p = tmp_path / "config.toml"
        p.write_text(
            f'temp_dir = "{tmp_path}/tmp"\n'
            "[security]\n"
            "sandbox_enabled = true\n"
            f'sandbox_ro_paths = ["{tmp_path}/tmp"]\n'
            "\n"
        )
        hits = self._warnings(p, caplog)
        assert hits, [r.getMessage() for r in caplog.records]
        # The entry as written, so an operator can find the line to delete.
        assert any(f"{tmp_path}/tmp" in m for m in hits), hits

    def test_an_entry_inside_the_control_root_is_named(self, tmp_path, caplog):
        """One user's tree rather than every user's, and still every task of
        theirs. Warned about for the same reason, and it is the shape a
        well-meaning "let the model read its own control dir" edit takes."""
        p = tmp_path / "config.toml"
        p.write_text(
            f'temp_dir = "{tmp_path}/tmp"\n'
            "[security]\n"
            "sandbox_enabled = true\n"
            f'sandbox_ro_paths = ["{tmp_path}/tmp/.control/alice"]\n'
            "\n"
        )
        assert self._warnings(p, caplog), [r.getMessage() for r in caplog.records]

    def test_a_narrow_entry_is_silent(self, tmp_path, caplog):
        """The control: a path beside the temp root is what the setting is
        for, and warning on it would train an operator to ignore the message.
        """
        p = tmp_path / "config.toml"
        p.write_text(
            f'temp_dir = "{tmp_path}/tmp"\n'
            "[security]\n"
            "sandbox_enabled = true\n"
            f'sandbox_ro_paths = ["{tmp_path}/srv/app"]\n'
            "\n"
        )
        assert not self._warnings(p, caplog)
        # Control: the same capture does see it when the entry is broad.
        caplog.clear()
        q = tmp_path / "broad.toml"
        q.write_text(
            f'temp_dir = "{tmp_path}/tmp"\n'
            "[security]\n"
            "sandbox_enabled = true\n"
            f'sandbox_ro_paths = ["{tmp_path}/tmp"]\n'
            "\n"
        )
        assert self._warnings(q, caplog)

    def test_no_sandbox_no_warning(self, tmp_path, caplog):
        """`build_bwrap_cmd` hands the command back unwrapped with the sandbox
        off, so the entry binds nothing and there is no boundary for it to
        widen. Same reasoning the credential pairing above uses, and the same
        *requested* flag: the effective one costs a subprocess and this path
        runs on every CLI invocation."""
        p = tmp_path / "config.toml"
        p.write_text(
            f'temp_dir = "{tmp_path}/tmp"\n'
            "[security]\n"
            "sandbox_enabled = false\n"
            f'sandbox_ro_paths = ["{tmp_path}/tmp"]\n'
            "\n"
        )
        assert not self._warnings(p, caplog)


    def test_it_is_said_once_per_process_not_once_per_load(self, tmp_path, caplog):
        """`load_config` runs on every host-side skill CLI the proxy spawns,
        which is once per model tool call. A multi-line warning on each of
        those is noise on a path the model reads, so the notice latches the way
        `_validate_brain_fallback`'s does."""
        p = tmp_path / "config.toml"
        p.write_text(
            f'temp_dir = "{tmp_path}/tmp"\n'
            "[security]\n"
            "sandbox_enabled = true\n"
            f'sandbox_ro_paths = ["{tmp_path}/tmp"]\n'
        )
        assert self._warnings(p, caplog)
        caplog.clear()
        assert not self._warnings(p, caplog)

    def test_a_relative_temp_dir_is_skipped_rather_than_guessed_at(
        self, tmp_path, caplog,
    ):
        """`Path.resolve()` on a relative value answers against the calling
        process's cwd, which differs between the daemon, the web app and a
        skill CLI — so the same config would warn in one and not another."""
        p = tmp_path / "config.toml"
        p.write_text(
            'temp_dir = "relative/tmp"\n'
            "[security]\n"
            "sandbox_enabled = true\n"
            'sandbox_ro_paths = ["relative"]\n'
        )
        assert not self._warnings(p, caplog)


class TestConfigMethods:
    def test_find_user_by_email_found(self):
        cfg = Config(users={
            "alice": UserConfig(email_addresses=["alice@example.com"]),
        })
        assert cfg.find_user_by_email("alice@example.com") == "alice"

    def test_find_user_by_email_case_insensitive(self):
        cfg = Config(users={
            "alice": UserConfig(email_addresses=["Alice@Example.COM"]),
        })
        assert cfg.find_user_by_email("alice@example.com") == "alice"

    def test_find_user_by_email_not_found(self):
        cfg = Config(users={
            "alice": UserConfig(email_addresses=["alice@example.com"]),
        })
        assert cfg.find_user_by_email("bob@example.com") is None

    def test_caldav_url(self):
        cfg = Config(nextcloud=NextcloudConfig(url="https://cloud.example.com"))
        assert cfg.caldav_url == "https://cloud.example.com/remote.php/dav"

    def test_get_user_found(self):
        user = UserConfig(display_name="Alice")
        cfg = Config(users={"alice": user})
        assert cfg.get_user("alice") is user

    def test_get_user_not_found(self):
        cfg = Config()
        assert cfg.get_user("nobody") is None

    def test_has_workspace_true(self):
        cfg = Config(workspace_path=Path("/mnt/nc"))
        assert cfg.has_workspace is True

    def test_workspace_path_derives_from_workspace_mount_path(self):
        mount = Path("/mnt/nc")
        cfg = Config(workspace_mount_path=mount)
        assert cfg.workspace_path == mount

    def test_explicit_workspace_path_wins(self):
        workspace = Path("/srv/app/istota/workspace")
        cfg = Config(
            workspace_path=workspace,
            workspace_mount_path=Path("/mnt/nc"),
        )
        assert cfg.workspace_path == workspace


class TestResolveUserTimezone:
    """`Config.resolve_user_timezone` is the single source of truth for a
    user's timezone, preferring the live ``user_profiles`` DB row over the
    in-memory ``UserConfig`` so web-UI edits take effect without a scheduler
    restart (ISSUE-099). Every timezone reader (prompt header, briefings,
    scheduled jobs, Garmin sync, subprocess env) routes through it.
    """

    def _make_config(self, tmp_path, *, user_tz="America/Los_Angeles"):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        return Config(
            db_path=db_path,
            users={"alice": UserConfig(timezone=user_tz)},
        )

    def test_db_row_wins_over_stale_in_memory_config(self, tmp_path):
        from istota import user_profiles
        cfg = self._make_config(tmp_path, user_tz="America/Los_Angeles")
        user_profiles.ensure_profile(cfg.db_path, "alice", timezone="Europe/Lisbon")
        assert cfg.resolve_user_timezone("alice") == "Europe/Lisbon"

    def test_falls_back_to_in_memory_when_no_db_row(self, tmp_path):
        cfg = self._make_config(tmp_path, user_tz="America/New_York")
        assert cfg.resolve_user_timezone("alice") == "America/New_York"

    def test_unknown_user_returns_utc(self, tmp_path):
        cfg = self._make_config(tmp_path)
        assert cfg.resolve_user_timezone("nobody") == "UTC"

    def test_no_db_path_uses_in_memory(self, tmp_path):
        cfg = Config(db_path=None, users={"alice": UserConfig(timezone="Asia/Tokyo")})
        assert cfg.resolve_user_timezone("alice") == "Asia/Tokyo"

    def test_does_not_validate_zone_name(self, tmp_path):
        # The Config helper returns the raw string; ZoneInfo validation is
        # the caller's job (so callers control the invalid-zone fallback).
        from istota import user_profiles
        cfg = self._make_config(tmp_path)
        user_profiles.ensure_profile(cfg.db_path, "alice", timezone="Not/AZone")
        assert cfg.resolve_user_timezone("alice") == "Not/AZone"

    def test_accepts_reused_connection(self, tmp_path):
        from istota import db, user_profiles
        cfg = self._make_config(tmp_path, user_tz="America/Los_Angeles")
        user_profiles.ensure_profile(cfg.db_path, "alice", timezone="Europe/Lisbon")
        with db.get_db(cfg.db_path) as conn:
            assert cfg.resolve_user_timezone("alice", conn=conn) == "Europe/Lisbon"

    def test_a_zone_never_chosen_reads_as_utc_unless_asked_otherwise(self, tmp_path):
        """#978: the stored '' is a user who never chose a zone. Cron, briefings
        and the prompt header run them on UTC; the row is still authoritative
        over the in-memory value, as a chosen zone is."""
        from istota import user_profiles
        cfg = self._make_config(tmp_path, user_tz="America/New_York")
        user_profiles.ensure_profile(cfg.db_path, "alice")
        assert cfg.resolve_user_timezone("alice") == "UTC"
        assert cfg.resolve_user_timezone("alice", default="") == ""

    def test_a_chosen_utc_is_not_read_as_never_chosen(self, tmp_path):
        from istota import user_profiles
        cfg = self._make_config(tmp_path)
        user_profiles.ensure_profile(cfg.db_path, "alice", timezone="UTC")
        assert cfg.resolve_user_timezone("alice", default="") == "UTC"

    def test_a_config_user_with_no_zone_has_none(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('[users.carol]\ndisplay_name = "Carol"\n')
        cfg = load_config(p)
        assert cfg.users["carol"].timezone == ""
        assert Config(users=cfg.users).resolve_user_timezone("carol") == "UTC"


class TestEmailReplyRoutingIsRetired:
    def test_a_toml_value_loads_with_a_warning(self, tmp_path, caplog):
        p = tmp_path / "config.toml"
        p.write_text(
            '[users.carol]\n'
            'email_addresses = ["carol@example.com"]\n'
            'email_reply_routing = "thread"\n'
        )
        with caplog.at_level("WARNING", logger="istota.config"):
            cfg = load_config(p)
        assert cfg.users["carol"].email_addresses == ["carol@example.com"]
        assert not hasattr(cfg.users["carol"], "email_reply_routing")
        assert any("email_reply_routing" in r.getMessage() for r in caplog.records)


class TestTrustedEmailSenders:
    def test_own_email_always_trusted(self):
        cfg = Config(users={
            "carol": UserConfig(email_addresses=["alice@example.com"]),
        })
        assert cfg.is_trusted_email_sender("carol", "alice@example.com") is True

    def test_own_email_case_insensitive(self):
        cfg = Config(users={
            "carol": UserConfig(email_addresses=["Alice@Example.COM"]),
        })
        assert cfg.is_trusted_email_sender("carol", "alice@example.com") is True

    def test_exact_match(self):
        cfg = Config(users={
            "carol": UserConfig(trusted_email_senders=["alice@example.com"]),
        })
        assert cfg.is_trusted_email_sender("carol", "Alice@Example.com") is True

    def test_domain_wildcard(self):
        cfg = Config(users={
            "carol": UserConfig(trusted_email_senders=["*@corp.com"]),
        })
        assert cfg.is_trusted_email_sender("carol", "anyone@corp.com") is True
        assert cfg.is_trusted_email_sender("carol", "anyone@sub.corp.com") is False

    def test_subdomain_wildcard(self):
        cfg = Config(users={
            "carol": UserConfig(trusted_email_senders=["*@*.corp.com"]),
        })
        assert cfg.is_trusted_email_sender("carol", "x@sub.corp.com") is True
        assert cfg.is_trusted_email_sender("carol", "x@corp.com") is False

    def test_no_match_returns_false(self):
        cfg = Config(users={
            "carol": UserConfig(trusted_email_senders=[]),
        })
        assert cfg.is_trusted_email_sender("carol", "stranger@evil.com") is False

    def test_unknown_user_returns_false(self):
        cfg = Config(users={})
        assert cfg.is_trusted_email_sender("nobody", "a@b.com") is False

    def test_multiple_patterns(self):
        cfg = Config(users={
            "carol": UserConfig(trusted_email_senders=[
                "alice@example.com",
                "*@example.org",
            ]),
        })
        assert cfg.is_trusted_email_sender("carol", "alice@example.com") is True
        assert cfg.is_trusted_email_sender("carol", "bob@example.org") is True
        assert cfg.is_trusted_email_sender("carol", "bob@evil.com") is False

    def test_alerts_channel_default_empty(self):
        uc = UserConfig()
        assert uc.alerts_channel == ""

    def test_trusted_email_senders_default_empty(self):
        uc = UserConfig()
        assert uc.trusted_email_senders == []

    def test_db_trusted_sender_checked_with_conn(self, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)

        cfg = Config(users={
            "carol": UserConfig(trusted_email_senders=[]),
        })

        with db.get_db(db_path) as conn:
            # Not trusted without DB entry
            assert cfg.is_trusted_email_sender("carol", "joe@example.com", conn) is False

            # Add to DB
            db.add_trusted_sender(conn, "carol", "joe@example.com")
            assert cfg.is_trusted_email_sender("carol", "joe@example.com", conn) is True

    def test_db_trusted_sender_not_checked_without_conn(self, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)

        cfg = Config(users={
            "carol": UserConfig(trusted_email_senders=[]),
        })

        with db.get_db(db_path) as conn:
            db.add_trusted_sender(conn, "carol", "joe@example.com")

        # Without conn, DB is not checked (backward compat)
        assert cfg.is_trusted_email_sender("carol", "joe@example.com") is False


class TestSenderNamedAsTrusted:
    @pytest.mark.parametrize("entry", ["partner@corp.com", "Partner@Corp.COM"])
    def test_a_named_entry_is_named_whatever_its_case(self, entry):
        cfg = Config(users={"carol": UserConfig(trusted_email_senders=[entry])})
        assert cfg.is_sender_named_as_trusted("carol", "PARTNER@corp.com") is True

    @pytest.mark.parametrize("entry", ["*", "*@corp.com", "p?rtner@corp.com", "[p]artner@corp.com"])
    def test_a_pattern_is_not_a_name(self, entry):
        cfg = Config(users={"carol": UserConfig(trusted_email_senders=[entry])})
        assert cfg.is_trusted_email_sender("carol", "partner@corp.com") is True
        assert cfg.is_sender_named_as_trusted("carol", "partner@corp.com") is False

    def test_another_named_entry_does_not_name_this_sender(self):
        cfg = Config(users={"carol": UserConfig(trusted_email_senders=["other@corp.com"])})
        assert cfg.is_sender_named_as_trusted("carol", "partner@corp.com") is False

    def test_an_own_address_is_not_a_name(self):
        cfg = Config(users={"carol": UserConfig(email_addresses=["carol@example.com"])})
        assert cfg.is_sender_named_as_trusted("carol", "carol@example.com") is False

    def test_unknown_user(self):
        assert Config().is_sender_named_as_trusted("nobody", "a@b.com") is False

    def test_a_runtime_row_is_a_name_only_with_a_connection(self, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        cfg = Config(users={"carol": UserConfig()})
        with db.get_db(db_path) as conn:
            assert cfg.is_sender_named_as_trusted("carol", "joe@example.com", conn) is False
            db.add_trusted_sender(conn, "carol", "joe@example.com")
            assert cfg.is_sender_named_as_trusted("carol", "JOE@example.com", conn) is True
            assert cfg.is_sender_named_as_trusted("carol", "joe@example.com") is False


class TestSenderFlagSettings:
    def test_defaults(self):
        from istota.config import SchedulerConfig

        sched = SchedulerConfig()
        assert sched.email_sender_flag_hold_threshold == 3
        assert sched.email_sender_flag_window_days == 90

    def test_loaded_from_scheduler_section(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(
            "[scheduler]\n"
            "email_sender_flag_hold_threshold = 5\n"
            "email_sender_flag_window_days = 0\n"
        )
        cfg = load_config(path)
        assert cfg.scheduler.email_sender_flag_hold_threshold == 5
        assert cfg.scheduler.email_sender_flag_window_days == 0


class TestTrustedEmailSendersExcludingOwnAddresses:
    """``include_own_addresses=False`` — the caller wants trust that is evidence
    of something beyond the (unauthenticated) ``From:`` claim itself. Used by the
    sender-match confirmation gate, which would otherwise be circular."""

    def test_own_email_not_trusted_when_excluded(self):
        cfg = Config(users={
            "carol": UserConfig(email_addresses=["alice@example.com"]),
        })
        assert cfg.is_trusted_email_sender(
            "carol", "alice@example.com", include_own_addresses=False,
        ) is False

    def test_own_email_case_insensitive_when_excluded(self):
        cfg = Config(users={
            "carol": UserConfig(email_addresses=["Alice@Example.COM"]),
        })
        assert cfg.is_trusted_email_sender(
            "carol", "alice@example.com", include_own_addresses=False,
        ) is False

    def test_config_pattern_still_trusted_when_own_excluded(self):
        cfg = Config(users={
            "carol": UserConfig(
                email_addresses=["alice@example.com"],
                trusted_email_senders=["alice@example.com"],
            ),
        })
        assert cfg.is_trusted_email_sender(
            "carol", "alice@example.com", include_own_addresses=False,
        ) is True

    def test_db_trust_still_honored_when_own_excluded(self, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)

        cfg = Config(users={
            "carol": UserConfig(email_addresses=["alice@example.com"]),
        })

        with db.get_db(db_path) as conn:
            assert cfg.is_trusted_email_sender(
                "carol", "alice@example.com", conn, include_own_addresses=False,
            ) is False

            db.add_trusted_sender(conn, "carol", "alice@example.com")
            assert cfg.is_trusted_email_sender(
                "carol", "alice@example.com", conn, include_own_addresses=False,
            ) is True

    def test_unknown_user_returns_false_when_own_excluded(self):
        cfg = Config(users={})
        assert cfg.is_trusted_email_sender(
            "nobody", "a@b.com", include_own_addresses=False,
        ) is False


class TestEmailConfig:
    def test_effective_smtp_user_fallback(self):
        ec = EmailConfig(imap_user="imap@example.com", smtp_user="")
        assert ec.effective_smtp_user == "imap@example.com"

    def test_effective_smtp_password_fallback(self):
        ec = EmailConfig(imap_password="imappass", smtp_password="")
        assert ec.effective_smtp_password == "imappass"

    def test_effective_smtp_user_explicit(self):
        ec = EmailConfig(imap_user="imap@example.com", smtp_user="smtp@example.com")
        assert ec.effective_smtp_user == "smtp@example.com"

    def test_confirm_sender_match_defaults_off(self):
        """Opt-in (ISSUE-227): the gate was dead code until now, so `off` is the
        behaviour every existing deployment already has. Defaulting it on would
        start holding every self-sent email as a side effect of a bug fix."""
        assert EmailConfig().confirm_sender_match == "off"

    def test_confirm_sender_match_loads_the_legacy_true_as_gate(self, tmp_path):
        """ISSUE-249 turned this key from a bool into a three-state policy. Both
        deploy paths still render a boolean, so `true` has to keep meaning exactly
        what it meant — hold every self-addressed message."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
confirm_sender_match = true
""")
        cfg = load_config(config_file)
        assert cfg.email.confirm_sender_match == "gate"

    def test_confirm_sender_match_loads_the_legacy_false_as_off(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
confirm_sender_match = false
""")
        cfg = load_config(config_file)
        assert cfg.email.confirm_sender_match == "off"

    def test_confirm_sender_match_accepts_a_boolean_rendered_as_a_string(self, tmp_path):
        """Ansible renders a YAML boolean into a quoted template slot as "False",
        so the string forms have to load as the booleans they came from or a
        deployment breaks on a value it did not choose."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
confirm_sender_match = "False"
""")
        cfg = load_config(config_file)
        assert cfg.email.confirm_sender_match == "off"

    def test_confirm_sender_match_omitted_from_toml_defaults_off(self, tmp_path):
        """Every deployment gets its value through load_config, not EmailConfig(),
        so the loader's own fallback is what the default actually means."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
imap_host = "imap.example.com"
""")
        cfg = load_config(config_file)
        assert cfg.email.confirm_sender_match == "off"

    def test_confirm_sender_match_verify_requires_an_authserv_id(self, tmp_path):
        """ISSUE-249 Gap 3. Unscoped, the verdict comes off whichever header
        arrived on top, which in the case the gate exists for is the sender's own
        — so `verify` without `authserv_id` gates on a value the sender writes.
        Refusing to load is how "requires" differs from "prefers"."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
confirm_sender_match = "verify"
""")
        with pytest.raises(ValueError, match="authserv_id"):
            load_config(config_file)

    def test_confirm_sender_match_verify_loads_with_an_authserv_id(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
confirm_sender_match = "verify"
authserv_id = "mx.example.com"
""")
        cfg = load_config(config_file)
        assert cfg.email.confirm_sender_match == "verify"

    def test_confirm_sender_match_rejects_an_unknown_policy(self, tmp_path):
        """A security control with a typo in it stops the process rather than
        picking a policy on the operator's behalf — same rule as
        outbound_approval_floor, and for the same reason: there is no neutral
        fallback, since `off` disables a gate that was asked for and `gate` holds
        every message on an instance that deliberately wrote `off`."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
confirm_sender_match = "verifty"
""")
        with pytest.raises(ValueError, match="confirm_sender_match"):
            load_config(config_file)

    def test_dmarc_canary_defaults_on(self):
        """ISSUE-228 — on by default: a deployment that never thinks to enable a
        drift detector is exactly the one that needs it."""
        assert EmailConfig().dmarc_canary is True

    def test_dmarc_canary_warn_on_missing_defaults_off(self):
        """Absence of a verdict is silent by default. A mail path that stamps no
        Authentication-Results at all would otherwise warn on every message."""
        assert EmailConfig().dmarc_canary_warn_on_missing is False

    def test_dmarc_canary_omitted_from_toml_keeps_both_defaults(self, tmp_path):
        """The loader fallback is what the default actually means in production."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
imap_host = "imap.example.com"
""")
        cfg = load_config(config_file)
        assert cfg.email.dmarc_canary is True
        assert cfg.email.dmarc_canary_warn_on_missing is False

    def test_dmarc_canary_loads_from_toml(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
dmarc_canary = false
dmarc_canary_warn_on_missing = true
""")
        cfg = load_config(config_file)
        assert cfg.email.dmarc_canary is False
        assert cfg.email.dmarc_canary_warn_on_missing is True

    def test_warn_on_missing_follows_a_set_authserv_id(self, tmp_path):
        """Setting authserv_id says the MTA stamps, which is when absence of a
        verdict should warn (ISSUE-746)."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
authserv_id = "mx.example.com"
""")
        cfg = load_config(config_file)
        assert cfg.email.dmarc_canary_warn_on_missing is True

    def test_warn_on_missing_written_off_stays_off_beside_an_authserv_id(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
authserv_id = "mx.example.com"
dmarc_canary_warn_on_missing = false
""")
        cfg = load_config(config_file)
        assert cfg.email.dmarc_canary_warn_on_missing is False

    def test_authserv_id_defaults_blank(self):
        """ISSUE-249 — blank keeps the pre-existing topmost-only read, so an
        existing deployment sees no change until the operator names their MTA."""
        assert EmailConfig().authserv_id == ""

    def test_authserv_id_omitted_from_toml_keeps_the_default(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
imap_host = "imap.example.com"
""")
        cfg = load_config(config_file)
        assert cfg.email.authserv_id == ""

    def test_authserv_id_loads_from_toml(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
authserv_id = "mx.example.com"
""")
        cfg = load_config(config_file)
        assert cfg.email.authserv_id == "mx.example.com"

    def test_authserv_id_with_a_version_number_warns(self, tmp_path, caplog):
        """RFC 8601 puts a version number directly after the authserv-id, and the
        operator is told to copy the value off a real header — so pasting
        `mx.example.com 1` is the plausible mistake. Nothing matches it and every
        message reads as unstamped, which is loud but says nothing about why."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
authserv_id = "mx.example.com 1"
""")
        with caplog.at_level("WARNING"):
            cfg = load_config(config_file)

        assert "authserv_id" in caplog.text
        # Warned, not corrected: an operator with a genuinely unusual id keeps it.
        assert cfg.email.authserv_id == "mx.example.com 1"

    def test_authserv_id_is_trimmed_without_warning(self, tmp_path, caplog):
        """Surrounding whitespace is a paste artefact, not a malformed id."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[email]
enabled = true
authserv_id = "  mx.example.com  "
""")
        with caplog.at_level("WARNING"):
            cfg = load_config(config_file)

        assert cfg.email.authserv_id == "mx.example.com"
        assert "authserv_id" not in caplog.text


class TestSleepCycleConfig:
    def test_defaults(self):
        sc = SleepCycleConfig()
        assert sc.enabled is True
        assert sc.cron == "0 2 * * *"
        assert sc.memory_retention_days == 0
        assert sc.lookback_hours == 24

    def test_config_default(self):
        cfg = Config()
        assert cfg.sleep_cycle.enabled is True

    def test_load_from_toml(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[sleep_cycle]
enabled = true
cron = "0 3 * * *"
memory_retention_days = 60
lookback_hours = 36
""")
        cfg = load_config(config_file)
        assert cfg.sleep_cycle.enabled is True
        assert cfg.sleep_cycle.cron == "0 3 * * *"
        assert cfg.sleep_cycle.memory_retention_days == 60
        assert cfg.sleep_cycle.lookback_hours == 36

    def test_load_native_brain_overrides_and_compaction_knobs(self, tmp_path):
        # NB-4 / NB-14: [brain.native] model overrides + compaction sizing knobs.
        from istota.llm.catalog import get_model_info, set_model_overrides

        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[brain]
kind = "native"

[brain.native]
model = "qwen/qwen3-thinking"
compaction_reserve_tokens = 1000
compaction_keep_recent_tokens = 3000

[brain.native.model_overrides."qwen/qwen3-thinking"]
supports_thinking = true
context_window = 32000
""")
        try:
            cfg = load_config(config_file)
            assert cfg.brain.native.compaction_reserve_tokens == 1000
            assert cfg.brain.native.compaction_keep_recent_tokens == 3000
            assert cfg.brain.native.model_overrides["qwen/qwen3-thinking"][
                "supports_thinking"
            ] is True
            # Applied globally to the catalog at load time.
            info = get_model_info("qwen/qwen3-thinking")
            assert info.supports_thinking is True
            assert info.context_window == 32000
        finally:
            set_model_overrides({})

    def test_native_model_catalog_fetch_defaults(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[brain]
kind = "native"

[brain.native]
model = "anthropic/claude-opus-4.8"
base_url = "https://openrouter.ai/api/v1"
""")
        cfg = load_config(config_file)
        assert cfg.brain.native.model_catalog_fetch is True
        assert cfg.brain.native.model_catalog_cache_ttl_hours == 24.0

    def test_native_model_catalog_fetch_overrides(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[brain]
kind = "native"

[brain.native]
model = "local/model"
model_catalog_fetch = false
model_catalog_cache_ttl_hours = 6
""")
        cfg = load_config(config_file)
        assert cfg.brain.native.model_catalog_fetch is False
        assert cfg.brain.native.model_catalog_cache_ttl_hours == 6.0

    def test_load_without_sleep_cycle(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[users.bob]
display_name = "Bob"
""")
        cfg = load_config(config_file)
        assert cfg.sleep_cycle.enabled is True

    def test_load_sleep_cycle_defaults(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[sleep_cycle]
enabled = true
""")
        cfg = load_config(config_file)
        sc = cfg.sleep_cycle
        assert sc.cron == "0 2 * * *"
        assert sc.memory_retention_days == 0
        assert sc.lookback_hours == 24


class TestChannelSleepCycleConfig:
    def test_defaults(self):
        csc = ChannelSleepCycleConfig()
        assert csc.enabled is True
        assert csc.cron == "0 3 * * *"
        assert csc.lookback_hours == 24
        assert csc.memory_retention_days == 0

    def test_config_default(self):
        cfg = Config()
        assert cfg.channel_sleep_cycle.enabled is True

    def test_load_from_toml(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[channel_sleep_cycle]
enabled = true
cron = "0 4 * * *"
lookback_hours = 48
memory_retention_days = 60
""")
        cfg = load_config(config_file)
        assert cfg.channel_sleep_cycle.enabled is True
        assert cfg.channel_sleep_cycle.cron == "0 4 * * *"
        assert cfg.channel_sleep_cycle.lookback_hours == 48
        assert cfg.channel_sleep_cycle.memory_retention_days == 60

    def test_load_defaults_when_not_set(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("")
        cfg = load_config(config_file)
        assert cfg.channel_sleep_cycle.enabled is True
        assert cfg.channel_sleep_cycle.cron == "0 3 * * *"


class TestResourceConfig:
    def test_defaults(self):
        rc = ResourceConfig(type="folder", path="/test")
        assert rc.type == "folder"
        assert rc.path == "/test"
        assert rc.name == ""
        assert rc.permissions == "read"

    def test_with_all_fields(self):
        rc = ResourceConfig(type="todo_file", path="/todo.md", name="Tasks", permissions="write")
        assert rc.type == "todo_file"
        assert rc.name == "Tasks"
        assert rc.permissions == "write"

    def test_obsolete_type_raises(self):
        """Direct construction with retired types raises — protects fixtures
        from drifting after the modules / connected services refactor and the
        Resources sunset (the c1423ba class of bugs)."""
        with pytest.raises(ValueError, match="retired"):
            ResourceConfig(type="karakeep", extra={"base_url": "https://x"})
        with pytest.raises(ValueError, match="retired"):
            ResourceConfig(type="feeds")
        with pytest.raises(ValueError, match="retired"):
            ResourceConfig(type="money")

    def test_obsolete_type_allowed_via_flag(self):
        """The TOML/DB loaders set ``_allow_obsolete=True`` so the migration
        step can absorb credentials before dropping the rows."""
        rc = ResourceConfig(
            type="karakeep", extra={"base_url": "https://x"}, _allow_obsolete=True,
        )
        assert rc.type == "karakeep"

    def test_user_config_default_empty_resources(self):
        uc = UserConfig()
        assert uc.resources == []

    def test_user_config_with_resources(self):
        uc = UserConfig(resources=[
            ResourceConfig(type="folder", path="/projects"),
            ResourceConfig(type="todo_file", path="/todo.md", permissions="write"),
        ])
        assert len(uc.resources) == 2
        assert uc.resources[0].type == "folder"
        assert uc.resources[1].permissions == "write"


class TestDeveloperConfig:
    def test_defaults(self):
        dev = DeveloperConfig()
        assert dev.enabled is False
        assert dev.repos_dir == ""
        assert dev.gitlab_url == "https://gitlab.com"
        assert dev.gitlab_token == ""
        assert dev.gitlab_username == ""
        assert dev.github_url == "https://github.com"
        assert dev.github_token == ""
        assert dev.github_username == ""
        assert dev.github_default_owner == ""
        assert dev.github_reviewer == ""
        # There is no public default for the third forge.
        assert dev.gitea_url == ""
        # The two REST endpoint allowlists are gone with the devbox proxy's
        # API actions — the real gh/glab run behind forge_cli.py instead.
        assert not hasattr(dev, "github_api_allowlist")
        assert not hasattr(dev, "gitlab_api_allowlist")
        # Forge CLI wrapper defaults.
        assert dev.forge_cli_extra_denied == []
        assert dev.forge_cli_permit == []
        assert dev.gh_bin_path == "/usr/local/bin/gh"
        assert dev.glab_bin_path == "/usr/local/bin/glab"
        assert dev.tea_bin_path == "/usr/local/bin/tea"
        # `api_timeout_seconds` went with the devbox proxy's httpx client:
        # nothing makes a REST call of its own any more.
        assert not hasattr(dev, "api_timeout_seconds")
        # Devbox proxy defaults.
        assert dev.devbox_proxy_enabled is True
        assert dev.devbox_proxy_socket_dir == "/var/run/istota"
        assert dev.devbox_proxy_audit_log == ""
        # Worktree reaping (ISSUE-288). On by default: the whole point was that
        # a retention rule nobody applied is the state that produced the leak.
        assert dev.worktree_reap_enabled is True
        assert dev.worktree_retention_hours == 24.0

    def test_load_worktree_reaping_from_toml(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
worktree_reap_enabled = false
worktree_retention_hours = 72
""")
        cfg = load_config(config_file)
        assert cfg.developer.worktree_reap_enabled is False
        # TOML gives an int for a bare `72`; the field is a float and the
        # reaper multiplies it by 3600, so either arrives at the same window.
        assert cfg.developer.worktree_retention_hours == 72

    def test_load_devbox_proxy_from_toml(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
devbox_proxy_enabled = false
devbox_proxy_socket_dir = "/run/istota"
devbox_proxy_audit_log = "/var/log/istota/devbox-proxy-audit.log"
""")
        cfg = load_config(config_file)
        assert cfg.developer.devbox_proxy_enabled is False
        assert cfg.developer.devbox_proxy_socket_dir == "/run/istota"
        assert cfg.developer.devbox_proxy_audit_log == "/var/log/istota/devbox-proxy-audit.log"

    def test_config_default(self):
        cfg = Config()
        assert cfg.developer.enabled is False

    def test_load_from_toml(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
gitlab_url = "https://gitlab.example.com"
gitlab_token = "glpat-test"
gitlab_username = "istota"
""")
        cfg = load_config(config_file)
        assert cfg.developer.enabled is True
        assert cfg.developer.repos_dir == "/srv/repos"
        assert cfg.developer.gitlab_url == "https://gitlab.example.com"
        assert cfg.developer.gitlab_token == "glpat-test"
        assert cfg.developer.gitlab_username == "istota"

    def test_load_github_from_toml(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
github_url = "https://github.example.com"
github_token = "ghp_test123"
github_username = "botuser"
github_default_owner = "myorg"
github_reviewer = "reviewer-user"
""")
        cfg = load_config(config_file)
        assert cfg.developer.github_url == "https://github.example.com"
        assert cfg.developer.github_token == "ghp_test123"
        assert cfg.developer.github_username == "botuser"
        assert cfg.developer.github_default_owner == "myorg"
        assert cfg.developer.github_reviewer == "reviewer-user"

    def test_a_file_gives_gitea_an_address_and_no_account(self, tmp_path, monkeypatch, caplog):
        """The account is a user's own, so the operator has nowhere to put one."""
        monkeypatch.setenv("ISTOTA_DEVELOPER_GITEA_TOKEN", "from-the-environment")
        account = ("gitea_token", "gitea_username", "gitea_default_owner", "gitea_reviewer")
        config_file = tmp_path / "config.toml"
        config_file.write_text("\n".join([
            "[developer]", 'gitea_url = "https://git.example.com"', 'tea_bin_path = "/opt/tea"',
            *(f'{key} = "from-the-file"' for key in account),
        ]))
        with caplog.at_level("WARNING", logger="istota.config"):
            dev = load_config(config_file).developer
        assert (dev.gitea_url, dev.tea_bin_path) == ("https://git.example.com", "/opt/tea")
        assert [getattr(dev, key) for key in account] == ["", "", "", ""]
        for key in account:
            assert f"developer.{key}" in caplog.text
        assert "from-the-file" not in caplog.text

    def test_load_gitlab_reviewer_from_toml(self, tmp_path):
        """ISSUE-289. `gitlab_reviewer` is the username `glab mr create
        --reviewer` resolves against; `gitlab_reviewer_id` is the numeric user
        id, kept because operators have it and it is what the API paths want,
        but read by nothing."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
gitlab_reviewer = "reviewer-user"
gitlab_reviewer_id = "1234567"
""")
        cfg = load_config(config_file)
        assert cfg.developer.gitlab_reviewer == "reviewer-user"
        assert cfg.developer.gitlab_reviewer_id == "1234567"

    def test_gitlab_reviewer_defaults_empty(self):
        dev = DeveloperConfig()
        assert dev.gitlab_reviewer == ""
        assert dev.gitlab_reviewer_id == ""

    def test_retired_keys_load_clean_and_inert(self, tmp_path):
        """Every deployed host has these three keys in its config.toml.
        `config.toml.j2` no longer renders them, but a host keeps its
        last-rendered file until Ansible runs again, and a hand-written
        config.toml may carry them for years. The loader ignores unknown keys
        by design, so they must load without raising and without reaching the
        DeveloperConfig constructor — a TypeError here would take the whole
        daemon down on upgrade, on every host at once."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
github_api_allowlist = ["GET /repos/*"]
gitlab_api_allowlist = ["GET /projects/*"]
api_timeout_seconds = 60
""")
        cfg = load_config(config_file)
        assert cfg.developer.enabled is True
        assert cfg.developer.repos_dir == "/srv/repos"
        assert not hasattr(cfg.developer, "github_api_allowlist")
        assert not hasattr(cfg.developer, "gitlab_api_allowlist")
        assert not hasattr(cfg.developer, "api_timeout_seconds")

    def test_load_forge_cli_knobs(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
forge_cli_extra_denied = ["gh pr merge", "repo view"]
forge_cli_permit = ["gh repo delete"]
gh_bin_path = "/opt/gh"
glab_bin_path = "/opt/glab"
""")
        cfg = load_config(config_file)
        assert cfg.developer.forge_cli_extra_denied == ["gh pr merge", "repo view"]
        assert cfg.developer.forge_cli_permit == ["gh repo delete"]
        assert cfg.developer.gh_bin_path == "/opt/gh"
        assert cfg.developer.glab_bin_path == "/opt/glab"

    def test_forge_cli_knob_given_as_a_bare_string(self, tmp_path):
        """`list("gh pr merge")` is eighteen one-character deny rules that
        match nothing, warn about nothing, and read in the config file exactly
        like a rule that is in force. A bare string is the plausible hand-edit,
        so take it as the single entry it was meant to be."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
forge_cli_extra_denied = "gh pr merge"
forge_cli_permit = ""
""")
        cfg = load_config(config_file)
        assert cfg.developer.forge_cli_extra_denied == ["gh pr merge"]
        assert cfg.developer.forge_cli_permit == []

    def test_dead_forge_cli_permit_is_warned_about(self, tmp_path, caplog):
        """A permit matching no rule is turning nothing off. Silence there
        reads exactly like a hatch that is still open."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
gitlab_token = "glpat-x"
forge_cli_permit = ["gh repo delete-repo"]
""")
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(config_file)
        assert any("forge_cli_permit" in r.getMessage() for r in caplog.records)

    def test_live_forge_cli_permit_is_not_warned_about(self, tmp_path, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
gitlab_token = "glpat-x"
forge_cli_permit = ["gh repo delete"]
""")
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(config_file)
        assert not any("forge_cli_permit" in r.getMessage() for r in caplog.records)

    def test_permit_cancelling_an_operator_addition_is_not_warned_about(
        self, tmp_path, caplog,
    ):
        """Cancelling your own extra_denied entry is a legitimate thing to
        write; warning about it is how a real warning gets ignored."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
gitlab_token = "glpat-x"
forge_cli_extra_denied = ["gh pr merge"]
forge_cli_permit = ["gh pr merge"]
""")
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(config_file)
        assert not any("forge_cli_permit" in r.getMessage() for r in caplog.records)

    def test_missing_forge_binary_is_warned_about(self, tmp_path, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text(f"""
[developer]
enabled = true
repos_dir = "/srv/repos"
github_token = "ghp-x"
gh_bin_path = "{tmp_path / 'no-such-gh'}"
""")
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(config_file)
        # Asserted as the condition rather than the phrasing: the wording now
        # comes from the doctor check, and a test that pins a sentence breaks on
        # every rewording while saying nothing about behaviour.
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "forge_binaries.gh" in messages
        assert str(tmp_path / "no-such-gh") in messages

    def test_no_binary_warning_without_a_token(self, tmp_path, caplog):
        """No token means no forge calls, so a missing binary is not yet a
        problem worth a line at every startup."""
        config_file = tmp_path / "config.toml"
        config_file.write_text(f"""
[developer]
enabled = true
repos_dir = "/srv/repos"
gh_bin_path = "{tmp_path / 'no-such-gh'}"
""")
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(config_file)
        assert not any("not found at" in r.getMessage() for r in caplog.records)

    def test_forge_tokens_without_the_skill_proxy_are_warned_about(
        self, tmp_path, caplog,
    ):
        """With the proxy off, `setup_env` grants `direct_token` in the policy
        file and the wrapper reads the ambient token, so forge commands work
        (pinned by `test_policy_grants_direct_tokens_only_with_the_proxy_off`).
        What the warning is about is where the token then sits: in the
        environment the model's own shell inherits, rather than injected per
        call. This assertion used to demand the opposite message — that every
        command would fail — which had stopped being true when the direct-token
        branch landed."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
github_token = "ghp-x"

[security]
skill_proxy_enabled = false
""")
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(config_file)
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "readable by anything else the task runs" in m for m in messages
        ), messages
        # The warning must not claim breakage: an operator told their forge
        # commands are dead turns the skill off rather than turning the proxy on.
        assert not any("every forge command will fail" in m for m in messages)

    def test_no_proxy_warning_when_the_proxy_is_on(self, tmp_path, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
github_token = "ghp-x"
""")
        with caplog.at_level("WARNING", logger="istota.config"):
            load_config(config_file)
        assert not any(
            "no credential proxy to ask" in r.getMessage() for r in caplog.records
        )

    def test_github_env_var_override(self, tmp_path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text("")
        monkeypatch.setenv("ISTOTA_DEVELOPER_GITHUB_TOKEN", "ghp_env_override")
        cfg = load_config(config_file)
        assert cfg.developer.github_token == "ghp_env_override"

    def test_load_defaults_when_not_set(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("")
        cfg = load_config(config_file)
        assert cfg.developer.enabled is False
        assert cfg.developer.gitlab_url == "https://gitlab.com"
        assert cfg.developer.github_url == "https://github.com"

    def test_partial_config(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[developer]
enabled = true
repos_dir = "/srv/repos"
""")
        cfg = load_config(config_file)
        assert cfg.developer.enabled is True
        assert cfg.developer.repos_dir == "/srv/repos"
        assert cfg.developer.gitlab_url == "https://gitlab.com"
        assert cfg.developer.gitlab_token == ""
        assert cfg.developer.github_url == "https://github.com"
        assert cfg.developer.github_token == ""


class TestMoneyModuleConfig:
    def test_lookup_defaults_on(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text(
            "workspace_path = '/srv/workspace'\n[nextcloud]\nurl = 'https://nc.example.com'\n"
        )
        assert load_config(config_file).money.autoclass_lookup is True

    def test_operator_can_switch_the_lookup_off(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("[money]\nautoclass_lookup = false\n")
        assert load_config(config_file).money.autoclass_lookup is False


class TestSiteConfig:
    def test_defaults(self):
        sc = SiteConfig()
        assert sc.hostname == ""

    def test_no_static_web_root_fields(self):
        """The agent-writable static web root was removed (ISSUE-194)."""
        sc = SiteConfig()
        assert not hasattr(sc, "enabled")
        assert not hasattr(sc, "base_path")

    def test_load_from_toml(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[site]
hostname = "istota.example.com"
""")
        cfg = load_config(config_file)
        assert cfg.site.hostname == "istota.example.com"

    def test_retired_keys_are_ignored_with_warning(self, tmp_path, caplog):
        """A stale [site] block from a pre-removal deploy must not fail load."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[site]
enabled = true
hostname = "istota.example.com"
base_path = "/srv/app/istota/html"
""")
        with caplog.at_level(logging.WARNING):
            cfg = load_config(config_file)
        assert cfg.site.hostname == "istota.example.com"
        assert "base_path" in caplog.text

    def test_load_defaults_when_not_set(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("")
        cfg = load_config(config_file)
        assert cfg.site.hostname == ""


        assert cfg.config_path == config_file

    def test_load_config_default_has_no_path(self):
        cfg = Config()
        assert cfg.config_path is None

    def test_load_config_honors_env_var(self, tmp_path, monkeypatch):
        """ISTOTA_CONFIG_PATH lets a subprocess find the parent's config."""
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        config_file = tmp_path / "from_env.toml"
        config_file.write_text('bot_name = "FromEnv"\n')
        # cwd is somewhere without a config/config.toml on the search list.
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("ISTOTA_CONFIG_PATH", str(config_file))
        cfg = load_config()
        assert cfg.config_path == config_file
        assert cfg.bot_name == "FromEnv"

    def test_load_config_explicit_path_overrides_env_var(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        env_cfg = tmp_path / "env.toml"
        env_cfg.write_text('bot_name = "FromEnv"\n')
        explicit_cfg = tmp_path / "explicit.toml"
        explicit_cfg.write_text('bot_name = "Explicit"\n')
        monkeypatch.setenv("ISTOTA_CONFIG_PATH", str(env_cfg))
        cfg = load_config(explicit_cfg)
        assert cfg.config_path == explicit_cfg
        assert cfg.bot_name == "Explicit"

    def test_load_config_env_var_missing_file_falls_through(self, tmp_path, monkeypatch):
        """If ISTOTA_CONFIG_PATH points at a missing file, search continues."""
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        monkeypatch.setenv("ISTOTA_CONFIG_PATH", str(tmp_path / "does_not_exist.toml"))
        # Isolate the search order from the developer/CI home: two candidates are
        # ~/src/config/config.toml and ~/.config/istota/config.toml (via
        # Path.home() → $HOME). Point HOME at the empty tmp dir so a real local
        # config (e.g. from a standalone `istota setup`) doesn't get picked up and
        # break the "nothing found" assertion. chdir handles the relative
        # config/config.toml candidate.
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        cfg = load_config()
        # Default Config — config_path stays None because nothing was loaded.
        assert cfg.config_path is None


class TestAdminUsersLoadConfig:
    def test_load_config_loads_admin_users(self, tmp_path, monkeypatch):
        admins_file = tmp_path / "admins"
        admins_file.write_text("alice\n")
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(admins_file))
        config_file = tmp_path / "config.toml"
        config_file.write_text("")
        cfg = load_config(config_file)
        assert cfg.admin_users == {"alice"}

    def test_load_config_no_admins_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "nonexistent"))
        config_file = tmp_path / "config.toml"
        config_file.write_text("")
        cfg = load_config(config_file)
        assert cfg.admin_users == set()


class TestIsAdminEmptyAdminSet:
    """An empty admin set fails closed once more than one user is configured (#745)."""

    def test_multi_user_empty_admin_set_makes_nobody_admin(self):
        cfg = Config(users={"alice": UserConfig(), "bob": UserConfig()}, admin_users=set())
        assert cfg.is_admin("alice") is False
        assert cfg.is_admin("bob") is False

    def test_single_user_empty_admin_set_keeps_the_fallback(self):
        cfg = Config(users={"alice": UserConfig()}, admin_users=set())
        assert cfg.is_admin("alice") is True

    def test_no_users_empty_admin_set_keeps_the_fallback(self):
        assert Config(admin_users=set()).is_admin("alice") is True

    def test_named_admins_decide_on_a_multi_user_config(self):
        cfg = Config(users={"alice": UserConfig(), "bob": UserConfig()}, admin_users={"Alice"})
        assert cfg.is_admin("alice") is True
        assert cfg.is_admin("bob") is False

    def test_loaded_multi_user_config_with_missing_admins_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "nonexistent"))
        config_file = tmp_path / "config.toml"
        config_file.write_text('[users.alice]\n[users.bob]\n')
        cfg = load_config(config_file, apply_db_overlays=False)
        assert set(cfg.users) == {"alice", "bob"}
        assert cfg.is_admin("alice") is False


class TestAdminWithStoredUsers:
    """The overlay-free reading of `is_admin`, for processes with no `config.users` (#745)."""

    def _db(self, tmp_path):
        from istota import db
        path = tmp_path / "istota.db"
        db.init_db(path)
        return path

    def test_stored_user_ids_reads_every_overlay_table(self, tmp_path):
        import sqlite3
        from istota import user_profiles
        from istota.config import stored_user_ids
        path = self._db(tmp_path)
        user_profiles.provision_user(path, "alice", {})
        with sqlite3.connect(path) as conn:
            conn.execute("INSERT INTO user_resources (user_id, resource_type, resource_path) "
                         "VALUES ('bob', 'folder', '/x')")
            conn.execute("INSERT INTO briefing_configs (user_id, name, cron_expression, "
                         "conversation_token, components) VALUES ('carol', 'm', '0 7 * * *', 't', '{}')")
            assert stored_user_ids(conn) == {"alice", "bob", "carol"}

    def test_two_stored_users_and_no_admins_is_nobody(self):
        from istota.config import is_admin_with_stored_users
        assert is_admin_with_stored_users(Config(), "alice", {"alice", "bob"}) is False

    def test_one_stored_user_keeps_the_fallback(self):
        from istota.config import is_admin_with_stored_users
        assert is_admin_with_stored_users(Config(), "alice", {"alice"}) is True

    def test_unknown_count_leaves_only_named_admins(self):
        from istota.config import is_admin_with_stored_users
        assert is_admin_with_stored_users(Config(), "alice", None) is False
        named = Config(admin_users={"alice"})
        assert is_admin_with_stored_users(named, "alice", None) is True
        assert is_admin_with_stored_users(named, "bob", None) is False


class TestWorkerConcurrencyConfig:
    def test_scheduler_new_worker_fields_from_toml(self, tmp_path, monkeypatch):
        """Explicit max_foreground_workers/max_background_workers parsed from TOML."""
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text(
            '[scheduler]\n'
            'max_foreground_workers = 8\n'
            'max_background_workers = 4\n'
        )
        cfg = load_config(p)
        assert cfg.scheduler.max_foreground_workers == 8
        assert cfg.scheduler.max_background_workers == 4

    def test_scheduler_defaults(self):
        """Default values for new fields."""
        cfg = Config()
        assert cfg.scheduler.max_foreground_workers == 5
        assert cfg.scheduler.max_background_workers == 3

    def test_user_config_worker_limits(self, tmp_path, monkeypatch):
        """Per-user worker limits parsed from TOML."""
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text(
            '[users.alice]\n'
            'display_name = "Alice"\n'
            'max_foreground_workers = 2\n'
            'max_background_workers = 3\n'
        )
        cfg = load_config(p)
        assert cfg.users["alice"].max_foreground_workers == 2
        assert cfg.users["alice"].max_background_workers == 3

    def test_user_config_worker_limits_defaults(self):
        """UserConfig defaults to 0/0 (use global default)."""
        from istota.config import UserConfig
        uc = UserConfig()
        assert uc.max_foreground_workers == 0
        assert uc.max_background_workers == 0

    def test_global_user_worker_defaults_from_toml(self, tmp_path, monkeypatch):
        """Global per-user worker defaults parsed from scheduler section."""
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text(
            '[scheduler]\n'
            'user_max_foreground_workers = 3\n'
            'user_max_background_workers = 2\n'
        )
        cfg = load_config(p)
        assert cfg.scheduler.user_max_foreground_workers == 3
        assert cfg.scheduler.user_max_background_workers == 2

    def test_global_user_worker_defaults(self):
        """Default global per-user limits are 2/1."""
        cfg = Config()
        assert cfg.scheduler.user_max_foreground_workers == 2
        assert cfg.scheduler.user_max_background_workers == 1

    def test_long_task_slot_defaults(self):
        cfg = Config()
        assert cfg.scheduler.long_task_threshold_minutes == 10
        assert cfg.scheduler.user_max_long_workers == 1
        assert cfg.scheduler.max_long_workers == 2

    def test_long_task_slot_keys_from_toml(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text(
            '[scheduler]\n'
            'long_task_threshold_minutes = 25\n'
            'user_max_long_workers = 2\n'
            'max_long_workers = 3\n'
        )
        cfg = load_config(p)
        assert cfg.scheduler.long_task_threshold_minutes == 25
        assert cfg.scheduler.user_max_long_workers == 2
        assert cfg.scheduler.max_long_workers == 3

    def test_long_task_slot_keys_are_coerced_to_int(self, tmp_path, monkeypatch):
        """These reach arithmetic that decides how many worker threads exist.
        A TOML string would compare against an int rather than raise anywhere
        a reader would look — the same reason the admission gate's keys are
        coerced rather than passed through."""
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text(
            '[scheduler]\n'
            'long_task_threshold_minutes = "25"\n'
            'user_max_long_workers = "2"\n'
            'max_long_workers = "3"\n'
        )
        cfg = load_config(p)
        assert cfg.scheduler.long_task_threshold_minutes == 25
        assert cfg.scheduler.user_max_long_workers == 2
        assert cfg.scheduler.max_long_workers == 3

    def test_task_cgroup_defaults(self):
        cfg = Config()
        assert cfg.scheduler.task_cgroup_enabled is True
        assert cfg.scheduler.task_memory_max_mb == 2048
        assert cfg.scheduler.task_swap_max_mb == 512
        assert cfg.scheduler.task_tmp_max_mb == 512
        assert cfg.scheduler.task_pids_max == 512
        assert cfg.scheduler.task_cpu_max_percent == 200

    def test_task_cgroup_keys_from_toml(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text(
            '[scheduler]\n'
            'task_cgroup_enabled = false\n'
            'task_memory_max_mb = 4096\n'
            'task_swap_max_mb = 1024\n'
            'task_tmp_max_mb = 0\n'
            'task_pids_max = 1024\n'
            'task_cpu_max_percent = 0\n'
        )
        cfg = load_config(p)
        assert cfg.scheduler.task_cgroup_enabled is False
        assert cfg.scheduler.task_memory_max_mb == 4096
        assert cfg.scheduler.task_swap_max_mb == 1024
        assert cfg.scheduler.task_tmp_max_mb == 0
        assert cfg.scheduler.task_pids_max == 1024
        assert cfg.scheduler.task_cpu_max_percent == 0

    def test_task_cgroup_keys_are_coerced_to_int(self, tmp_path, monkeypatch):
        """These reach arithmetic whose result is written into a kernel file.
        A TOML string would raise `can't multiply sequence` from inside the
        spawn path — a task failure attributed to the brain, not the config."""
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text(
            '[scheduler]\n'
            'task_memory_max_mb = "4096"\n'
            'task_swap_max_mb = "256"\n'
            'task_tmp_max_mb = "128"\n'
            'task_pids_max = "1024"\n'
            'task_cpu_max_percent = "150"\n'
        )
        cfg = load_config(p)
        assert cfg.scheduler.task_memory_max_mb == 4096
        assert cfg.scheduler.task_swap_max_mb == 256
        assert cfg.scheduler.task_tmp_max_mb == 128
        assert cfg.scheduler.task_pids_max == 1024
        assert cfg.scheduler.task_cpu_max_percent == 150

    def test_load_config_user_worker_defaults_match_dataclass(self, tmp_path, monkeypatch):
        """load_config() without explicit settings should match Config() defaults."""
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text('[scheduler]\n')
        cfg = load_config(p)
        defaults = Config()
        assert cfg.scheduler.user_max_foreground_workers == defaults.scheduler.user_max_foreground_workers
        assert cfg.scheduler.user_max_background_workers == defaults.scheduler.user_max_background_workers

    def test_effective_user_workers_uses_global_default(self):
        """When user has 0 (not set), effective value comes from global default."""
        from istota.config import UserConfig
        cfg = Config()
        cfg.scheduler.user_max_foreground_workers = 3
        cfg.scheduler.user_max_background_workers = 2
        cfg.users["alice"] = UserConfig()  # 0/0 = use global
        assert cfg.effective_user_max_fg_workers("alice") == 3
        assert cfg.effective_user_max_bg_workers("alice") == 2

    def test_effective_user_workers_per_user_override(self):
        """Per-user setting overrides global default."""
        from istota.config import UserConfig
        cfg = Config()
        cfg.scheduler.user_max_foreground_workers = 1
        cfg.scheduler.user_max_background_workers = 1
        cfg.users["alice"] = UserConfig(max_foreground_workers=4, max_background_workers=2)
        assert cfg.effective_user_max_fg_workers("alice") == 4
        assert cfg.effective_user_max_bg_workers("alice") == 2

    def test_effective_user_workers_unknown_user(self):
        """Unknown user gets global default."""
        cfg = Config()
        cfg.scheduler.user_max_foreground_workers = 2
        cfg.scheduler.user_max_background_workers = 3
        assert cfg.effective_user_max_fg_workers("unknown") == 2
        assert cfg.effective_user_max_bg_workers("unknown") == 3

    def test_parsed_user_defaults_to_global_workers(self, tmp_path, monkeypatch):
        """User loaded without explicit worker limits uses global default."""
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text(
            '[scheduler]\n'
            'user_max_foreground_workers = 3\n'
            '\n'
            '[users.alice]\n'
            'display_name = "Alice"\n'
        )
        cfg = load_config(p)
        # alice doesn't set worker limits, so effective should use global
        assert cfg.effective_user_max_fg_workers("alice") == 3
        assert cfg.users["alice"].max_foreground_workers == 0  # sentinel, not 1


# ---------------------------------------------------------------------------
# TestMemorySystemConfigDefaults
# ---------------------------------------------------------------------------


class TestMemorySystemConfigDefaults:
    def test_sleep_cycle_auto_load_dated_days_default(self):
        cfg = SleepCycleConfig()
        assert cfg.auto_load_dated_days == 3

    def test_sleep_cycle_curate_user_memory_default(self):
        cfg = SleepCycleConfig()
        assert cfg.curate_user_memory is False

    def test_memory_search_auto_recall_default(self):
        cfg = MemorySearchConfig()
        assert cfg.auto_recall is False

    def test_memory_search_auto_recall_limit_default(self):
        cfg = MemorySearchConfig()
        assert cfg.auto_recall_limit == 5

    def test_memory_search_enabled_by_default(self):
        cfg = MemorySearchConfig()
        assert cfg.enabled is True

    def test_config_max_memory_chars_default(self):
        cfg = Config()
        assert cfg.max_memory_chars == 0


class TestMemorySystemConfigLoading:
    def test_load_sleep_cycle_auto_load_dated_days(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text(
            '[sleep_cycle]\n'
            'enabled = true\n'
            'auto_load_dated_days = 7\n'
            'curate_user_memory = true\n'
        )
        cfg = load_config(p)
        assert cfg.sleep_cycle.auto_load_dated_days == 7
        assert cfg.sleep_cycle.curate_user_memory is True

    def test_load_memory_search_auto_recall(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text(
            '[memory_search]\n'
            'enabled = true\n'
            'auto_recall = true\n'
            'auto_recall_limit = 10\n'
        )
        cfg = load_config(p)
        assert cfg.memory_search.auto_recall is True
        assert cfg.memory_search.auto_recall_limit == 10

    def test_load_max_memory_chars(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text('max_memory_chars = 5000\n')
        cfg = load_config(p)
        assert cfg.max_memory_chars == 5000

    def test_load_defaults_when_not_set(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        p = tmp_path / "config.toml"
        p.write_text('db_path = "test.db"\n')
        cfg = load_config(p)
        assert cfg.sleep_cycle.auto_load_dated_days == 3
        assert cfg.sleep_cycle.curate_user_memory is False
        assert cfg.memory_search.auto_recall is False
        assert cfg.memory_search.auto_recall_limit == 5
        assert cfg.max_memory_chars == 0


class TestNextcloudSharingCeiling:
    """`[nextcloud.sharing]`: the operator's cap on what the Connections card may share."""

    def test_defaults_to_full_for_both_kinds(self, tmp_path):
        cfg = load_config(tmp_path / "nonexistent.toml")
        assert cfg.nextcloud.sharing.calendars == "full"
        assert cfg.nextcloud.sharing.contacts == "full"

    def test_loads_each_level(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('[nextcloud.sharing]\ncalendars = "readonly"\ncontacts = "off"\n')
        cfg = load_config(p)
        assert cfg.nextcloud.sharing.calendars == "readonly"
        assert cfg.nextcloud.sharing.contacts == "off"

    def test_an_invalid_value_falls_back_to_off_not_the_default(self, tmp_path, caplog):
        from istota.config_mapper import collect_problems

        p = tmp_path / "config.toml"
        p.write_text('[nextcloud.sharing]\ncalendars = "read-only"\n')
        with caplog.at_level(logging.WARNING), collect_problems() as problems:
            cfg = load_config(p)
        assert cfg.nextcloud.sharing.calendars == "off"
        assert cfg.nextcloud.sharing.contacts == "full"
        assert [(pr["kind"], pr["path"]) for pr in problems] == [
            ("discarded", ("nextcloud", "sharing", "calendars")),
        ]
        warning = next(r.getMessage() for r in caplog.records if "nextcloud.sharing.calendars" in r.getMessage())
        assert "'readonly'" in warning and "'off'" in warning

    def test_a_non_string_value_falls_back_to_off(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('[nextcloud.sharing]\ncontacts = true\n')
        assert load_config(p).nextcloud.sharing.contacts == "off"

    def test_field_choices_carry_both_keys(self):
        from istota.config import FIELD_CHOICES, NEXTCLOUD_SHARING_LEVELS

        assert NEXTCLOUD_SHARING_LEVELS == ("off", "readonly", "full")
        assert FIELD_CHOICES[("nextcloud", "sharing", "calendars")] == NEXTCLOUD_SHARING_LEVELS
        assert FIELD_CHOICES[("nextcloud", "sharing", "contacts")] == NEXTCLOUD_SHARING_LEVELS


class TestVpnConfig:
    """`[vpn]`: what the loader keeps, what it drops, and why an enabled VPN cannot start."""

    PUBLIC_KEY = "A" * 43 + "="
    NAMED = 'enabled = true\nprovider = "mullvad"\naddress = "10.64.0.2/32"\n'
    CUSTOM = (
        'enabled = true\nprovider = "custom"\naddress = "10.64.0.2/32"\n'
        f'endpoint = "192.0.2.10:51820"\npublic_key = "{PUBLIC_KEY}"\n'
    )

    @staticmethod
    def _load(tmp_path, body):
        from istota.config_mapper import collect_problems

        p = tmp_path / "config.toml"
        p.write_text("[vpn]\n" + body)
        with collect_problems() as problems:
            config = load_config(p, apply_db_overlays=False)
        return config.vpn, [
            (found["kind"], found["path"][1], found["message"])
            for found in problems if found["path"][:1] == ("vpn",) and len(found["path"]) > 1
        ]

    def test_it_is_off_by_default(self):
        vpn = Config().vpn
        assert vpn.enabled is False
        assert (vpn.provider, vpn.address, vpn.endpoint, vpn.public_key) == ("", "", "", "")
        assert vpn.hosts == vpn.countries == vpn.cities == vpn.relays == []
        assert vpn.problem() is None
        assert vpn.uses == ["browser", "web_fetch", "feeds"]
        assert vpn.when_down == "direct"

    @pytest.mark.parametrize("raw,kept", [
        ('["feeds"]', ["feeds"]),
        ('[" browser ", "feeds", "feeds"]', ["browser", "feeds"]),
        ("[]", []),
    ])
    def test_uses_names_the_parts_and_an_empty_list_is_none_of_them(self, tmp_path, raw, kept):
        vpn, problems = self._load(tmp_path, self.NAMED + f"uses = {raw}\n")
        assert vpn.uses == kept and problems == []
        assert vpn.problem() is None

    def test_an_unknown_part_is_refused_by_name(self, tmp_path):
        vpn, problems = self._load(tmp_path, self.NAMED + 'uses = ["browser", "calendar"]\n')
        assert vpn.uses == ["browser"]
        ((kind, name, message),) = problems
        assert (kind, name) == ("discarded", "uses")
        assert "'calendar'" in message and "browser, web_fetch or feeds" in message

    @pytest.mark.parametrize("raw", ['["browsr"]', '[""]', "[true]", "[[]]", '"browser"', '""', "0", "true"])
    def test_a_list_with_no_valid_part_is_every_part_and_never_none(self, tmp_path, raw):
        """Read as none, a typing mistake would send every read out directly."""
        vpn, problems = self._load(tmp_path, self.NAMED + f"uses = {raw}\n")
        assert vpn.uses == ["browser", "web_fetch", "feeds"]
        assert ("discarded", "uses") in [(kind, name) for kind, name, _ in problems]

    @pytest.mark.parametrize("raw,kept", [('"direct"', "direct"), ('"block"', "block"), ('" block "', "block")])
    def test_when_down_takes_its_two_words(self, tmp_path, raw, kept):
        vpn, problems = self._load(tmp_path, self.NAMED + f"when_down = {raw}\n")
        assert vpn.when_down == kept and problems == []

    @pytest.mark.parametrize("raw", ['"closed"', '"Direct"', '""', "0", "true", "false", '["direct"]'])
    def test_any_other_when_down_is_block(self, tmp_path, caplog, raw):
        """Read as the default, a typing mistake would send reads out directly."""
        vpn, problems = self._load(tmp_path, self.NAMED + f"when_down = {raw}\n")
        assert vpn.when_down == "block"
        assert problems[-1][:2] == ("discarded", "when_down")
        assert "direct or block" in problems[-1][2]
        assert any(r.levelname == "WARNING" and "when_down" in r.getMessage() for r in caplog.records)
        assert vpn.problem() is None

    def test_a_named_provider_with_a_country_loads_clean(self, tmp_path):
        vpn, problems = self._load(
            tmp_path, self.NAMED + 'hosts = ["example.com"]\ncountries = ["Poland"]\n',
        )
        assert vpn.enabled is True
        assert vpn.hosts == ["example.com"] and vpn.countries == ["Poland"]
        assert vpn.problem() is None and problems == []

    @pytest.mark.parametrize("raw", ['"true"', "1", '"yes"', "[true]"])
    def test_only_a_real_boolean_turns_it_on(self, tmp_path, raw):
        vpn, problems = self._load(tmp_path, f"enabled = {raw}\n")
        assert vpn.enabled is False
        assert [(kind, name) for kind, name, _ in problems] == [("discarded", "enabled")]

    def test_a_bad_host_is_dropped_and_the_rest_are_normalised(self, tmp_path):
        vpn, problems = self._load(
            tmp_path,
            'hosts = [" Example.COM. ", "example.com", "https://example.org", "www.*.example.net",'
            ' "example.net:443", "", "a.example\\n"]\n',
        )
        assert vpn.hosts == ["example.com", "a.example"]
        assert [(kind, name) for kind, name, _ in problems] == [("discarded", "hosts")]
        assert "https://example.org" in problems[0][2] and "www.*.example.net" in problems[0][2]

    def test_place_names_keep_their_letters_and_refuse_a_separator(self, tmp_path):
        good = ["Bosnia and Herzegovina", "São Paulo", "St. John's", "Frankfurt-Main"]
        vpn, problems = self._load(
            tmp_path, self.NAMED + f'cities = {good + ["Oslo,Bergen", "$HOME", "Oslo1", "-"]!r}\n',
        )
        assert vpn.cities == good
        assert [(kind, name) for kind, name, _ in problems] == [("discarded", "cities")]
        assert vpn.problem() is None

    def test_a_relay_is_a_lowercase_host_name(self, tmp_path):
        vpn, problems = self._load(
            tmp_path, self.NAMED + 'relays = ["pl-waw-wg-101", "pl128.example.com", "PL_WAW"]\n',
        )
        assert vpn.relays == ["pl-waw-wg-101", "pl128.example.com"]
        assert [(kind, name) for kind, name, _ in problems] == [("discarded", "relays")]

    @pytest.mark.parametrize("name", ["countries", "cities", "relays"])
    @pytest.mark.parametrize("raw", ['["!!"]', '"Poland"', "[[]]", '[""]', "true"])
    def test_an_exit_list_with_nothing_valid_is_a_problem_not_any_country(self, tmp_path, name, raw):
        vpn, problems = self._load(tmp_path, self.NAMED + f"{name} = {raw}\n")
        assert getattr(vpn, name) == []
        assert name in vpn.problem()
        assert ("discarded", name) in [(kind, path) for kind, path, _ in problems]

    def test_an_empty_exit_list_is_no_limit(self, tmp_path):
        vpn, problems = self._load(tmp_path, self.NAMED + "countries = []\n")
        assert vpn.problem() is None and problems == []

    def test_relays_win_and_the_ignored_keys_are_named(self, tmp_path):
        vpn, problems = self._load(
            tmp_path, self.NAMED + 'countries = ["Poland"]\nrelays = ["pl-waw-wg-101"]\n',
        )
        assert vpn.problem() is None
        assert [(kind, name) for kind, name, _ in problems] == [("warning", "countries")]
        assert "relays" in problems[0][2]

    @pytest.mark.parametrize("provider", ["", "Mullvad", "nosuchvpn"])
    def test_an_unknown_provider_is_kept_and_is_a_problem(self, tmp_path, provider):
        vpn, problems = self._load(
            tmp_path, self.NAMED.replace("mullvad", provider),
        )
        assert vpn.provider == provider
        assert "provider" in vpn.problem()
        assert [kind for kind, *_ in problems] == ["warning"]

    @pytest.mark.parametrize("address", ["", "10.64.0.2/33", "example.com", "10.64.0.2/32,2001:db8::2/128"])
    def test_an_address_that_is_not_one_ipv4_interface_is_a_problem(self, tmp_path, address):
        vpn, _ = self._load(tmp_path, self.NAMED.replace("10.64.0.2/32", address))
        assert vpn.address == address
        assert "address" in vpn.problem()

    @pytest.mark.parametrize("name", [
        "provider", "address", "endpoint", "uses", "when_down", "hosts", "countries", "cities", "relays",
    ])
    def test_a_key_in_the_wrong_field_is_repeated_nowhere(self, tmp_path, caplog, name):
        import json

        body = {"provider": "custom" if name == "endpoint" else "mullvad", "address": "10.64.0.2/32"}
        key = "k" * 43 + "="
        body[name] = [key] if name in ("uses", "hosts", "countries", "cities", "relays") else key
        vpn, problems = self._load(
            tmp_path, "enabled = true\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in body.items()),
        )
        assert problems
        assert key not in f"{problems} {vpn.problem()} {caplog.text}"

    @pytest.mark.parametrize("name", [f.name for f in dataclasses.fields(VpnConfig) if f.name != "emptied_exits"])
    def test_a_key_in_a_value_of_the_wrong_type_is_repeated_nowhere(self, tmp_path, caplog, name):
        """Each is refused by the mapper, before the `[vpn]` rules see it."""
        key = "k" * 43 + "="
        takes_text = type(getattr(VpnConfig(), name)) is str
        value = f'["{key}"]' if takes_text else f'"{key}"'
        _vpn, problems = self._load(tmp_path, f"{name} = {value}\n")
        (said, *_) = [message for _kind, path, message in problems if path == name]
        assert "(a key)" in said and name in said
        assert key not in f"{problems} {caplog.text}"

    def test_a_key_as_an_item_of_the_wrong_type_is_not_repeated(self, tmp_path, caplog):
        key = "k" * 43 + "="
        _vpn, problems = self._load(tmp_path, f'hosts = [["{key}"]]\n')
        assert problems and key not in f"{problems} {caplog.text}"

    def test_an_ipv6_address_is_dropped(self, tmp_path):
        vpn, problems = self._load(tmp_path, self.NAMED.replace("10.64.0.2/32", "2001:db8::2/128"))
        assert vpn.address == "" and "address" in vpn.problem()
        assert ("discarded", "address") in [(kind, name) for kind, name, _ in problems]

    def test_a_bare_address_gets_its_prefix(self, tmp_path):
        vpn, problems = self._load(tmp_path, self.NAMED.replace("10.64.0.2/32", "10.64.0.2"))
        assert vpn.address == "10.64.0.2/32" and problems == []

    def test_custom_needs_an_endpoint_and_a_public_key(self, tmp_path):
        vpn, problems = self._load(tmp_path, self.CUSTOM)
        assert vpn.problem() is None and problems == []

    @pytest.mark.parametrize("endpoint", [
        "", "vpn.example.com:51820", "192.0.2.10", "192.0.2.10:0", "192.0.2.10:65536",
        "192.0.2.10:+80", "[2001:db8::1]:51820",
    ])
    def test_custom_with_a_bad_endpoint_is_a_problem(self, tmp_path, endpoint):
        vpn, _ = self._load(tmp_path, self.CUSTOM.replace("192.0.2.10:51820", endpoint))
        assert vpn.endpoint == endpoint
        assert "endpoint" in vpn.problem()

    @pytest.mark.parametrize("key", ["", "c2hvcnQ=", "not base64 at all", "A" * 44])
    def test_custom_with_a_bad_public_key_is_a_problem(self, tmp_path, key):
        vpn, problems = self._load(tmp_path, self.CUSTOM.replace(self.PUBLIC_KEY, key))
        assert vpn.public_key == key
        assert "public_key" in vpn.problem()
        # A private key pasted here by mistake must not reach a log.
        assert not key or all(key not in message for *_, message in problems)

    def test_custom_ignores_the_exit_lists(self, tmp_path):
        vpn, problems = self._load(tmp_path, self.CUSTOM + 'countries = ["Poland"]\ncities = ["!!"]\n')
        assert vpn.problem() is None
        assert ("warning", "countries") in [(kind, name) for kind, name, _ in problems]

    def test_a_named_provider_ignores_the_server_keys(self, tmp_path):
        vpn, problems = self._load(
            tmp_path, self.NAMED + f'endpoint = "nowhere"\npublic_key = "{self.PUBLIC_KEY}"\n',
        )
        assert vpn.problem() is None
        assert [(kind, name) for kind, name, _ in problems] == [
            ("warning", "endpoint"), ("warning", "public_key"),
        ]

    def test_windscribe_cannot_pick_a_country(self, tmp_path):
        named = self.NAMED.replace("mullvad", "windscribe")
        vpn, problems = self._load(tmp_path, named + 'countries = ["Poland"]\n')
        assert "windscribe" in vpn.problem() and [kind for kind, *_ in problems] == ["warning"]
        vpn, _ = self._load(tmp_path, named + 'cities = ["Warsaw"]\n')
        assert vpn.problem() is None
        vpn, _ = self._load(tmp_path, named + 'countries = ["Poland"]\nrelays = ["pl-1.example.com"]\n')
        assert vpn.problem() is None

    def test_an_incomplete_vpn_that_is_off_says_nothing(self, tmp_path):
        vpn, problems = self._load(tmp_path, 'provider = "custom"\n')
        assert vpn.problem() is None and problems == []

    EXITS = 'exits = { malmo = ["se-mma-wg-101", "se-mma-wg-102"], oslo = ["no-osl-wg-001"] }\n'

    def test_named_exits_and_their_hosts_load_clean(self, tmp_path):
        vpn, problems = self._load(
            tmp_path,
            self.NAMED + self.EXITS
            + 'host_exits = { " *.PL. " = "malmo", "Example.com" = "oslo", "a.example" = "default" }\n',
        )
        assert problems == [] and vpn.problem() is None
        assert vpn.exits == {"malmo": ["se-mma-wg-101", "se-mma-wg-102"], "oslo": ["no-osl-wg-001"]}
        assert vpn.host_exits == {"pl": "malmo", "example.com": "oslo", "a.example": "default"}

    @pytest.mark.parametrize("name", ["default", "Malmo", "1a", "_a", "mal-mo", "m" * 33, "", "malmo\\n"])
    def test_a_bad_exit_name_is_dropped(self, tmp_path, name):
        vpn, problems = self._load(
            tmp_path, self.NAMED + f'exits = {{ "{name}" = ["se-mma-wg-101"], oslo = ["no-osl-wg-001"] }}\n',
        )
        assert vpn.exits == {"oslo": ["no-osl-wg-001"]}
        assert [(kind, path) for kind, path, _ in problems] == [("discarded", "exits")]
        assert vpn.problem() is None

    def test_an_exit_over_a_limit_is_dropped(self, tmp_path):
        import json

        relays = [f"se-mma-wg-{n:03}" for n in range(1, 12)]
        exits = {"ten": relays[:10], "eleven": relays, **{f"e{n}": relays[:1] for n in range(1, 17)}}
        body = ", ".join(f"{name} = {json.dumps(value)}" for name, value in exits.items())
        vpn, problems = self._load(tmp_path, self.NAMED + f"exits = {{ {body} }}\n")
        assert list(vpn.exits) == ["ten", *(f"e{n}" for n in range(1, 16))]
        assert vpn.exits["ten"] == relays[:10]
        assert [(kind, path) for kind, path, _ in problems] == [("discarded", "exits")] * 2
        assert "eleven" in problems[0][2] and "10" in problems[0][2]
        assert "e16" in problems[1][2] and "16" in problems[1][2]

    def test_a_bad_relay_is_dropped_and_the_rest_are_kept(self, tmp_path):
        vpn, problems = self._load(
            tmp_path,
            self.NAMED + 'exits = { malmo = [" se-mma-wg-101 ", "se-mma-wg-101", "se-mma-ovpn-101", '
            '"se-mma-wg-1", "se-mma-wg-101.example.com", 7] }\n',
        )
        assert vpn.exits == {"malmo": ["se-mma-wg-101"]}
        assert [(kind, path) for kind, path, _ in problems] == [("discarded", "exits")]
        assert "se-mma-ovpn-101" in problems[0][2] and "7" in problems[0][2]

    @pytest.mark.parametrize("raw", ["[]", '["bad"]', '"se-mma-wg-101"', "3", "{ a = 1 }"])
    def test_an_exit_left_with_no_relay_is_kept_empty(self, tmp_path, raw):
        """Its reads must fail rather than leave from another exit."""
        vpn, problems = self._load(tmp_path, self.NAMED + f"exits = {{ malmo = {raw} }}\n")
        assert vpn.exits == {"malmo": []}
        assert "no relay" in problems[-1][2]
        assert {(kind, path) for kind, path, _ in problems} == {("discarded", "exits")}
        assert vpn.problem() is None

    @pytest.mark.parametrize("raw,kept", [
        ('{ country = " Sweden ", city = "Malmö" }', {"country": "Sweden", "city": "Malmö"}),
        ('{ country = "USA" }', {"country": "USA", "city": ""}),
        ('{ country = "USA", city = "" }', {"country": "USA", "city": ""}),
        ('{ country = "USA", city = "New York, NY" }', {"country": "USA", "city": "New York, NY"}),
        (f'{{ country = "{"a" * 64}" }}', {"country": "a" * 64, "city": ""}),
    ])
    def test_an_exit_can_be_a_place(self, tmp_path, raw, kept):
        vpn, problems = self._load(tmp_path, self.NAMED + f"exits = {{ there = {raw}, malmo = ['se-mma-wg-101'] }}\n")
        assert vpn.exits == {"there": kept, "malmo": ["se-mma-wg-101"]}
        assert problems == [] and vpn.problem() is None

    @pytest.mark.parametrize("raw", [
        "{}", '{ city = "Malmö" }', '{ country = "" }', '{ country = 46 }', '{ country = ["Sweden"] }',
        '{ country = "Sweden", town = "Malmö" }', '{ country = "Sweden", city = 7 }',
        '{ country = "Sweden", city = "Malmo1" }', '{ country = "Sweden", city = "-" }',
        '{ country = "Sweden", city = "Mal\\nmo" }', f'{{ country = "{"a" * 65}" }}',
    ])
    def test_a_bad_place_is_an_exit_with_no_relay(self, tmp_path, raw):
        """A mistake in the city must not become the whole country."""
        vpn, problems = self._load(tmp_path, self.NAMED + f'exits = {{ malmo = {raw} }}\nhost_exits = {{ se = "malmo" }}\n')
        assert vpn.exits == {"malmo": []}
        assert [(kind, path) for kind, path, _ in problems] == [("discarded", "exits")] * 2
        assert "malmo" in problems[0][2] and "country" in problems[0][2] and "no relay" in problems[1][2]
        assert vpn.route("feeds").way("a.se", True).relays == ()

    def test_a_place_counts_toward_the_limit_of_exits(self, tmp_path):
        body = ", ".join(f'e{n} = {{ country = "Sweden" }}' for n in range(17))
        vpn, problems = self._load(tmp_path, self.NAMED + f"exits = {{ {body} }}\n")
        assert len(vpn.exits) == 16
        assert "e16" in problems[0][2]

    @pytest.mark.parametrize("provider,place", [("mullvad", Place("Sweden", "Malmö")), ("nordvpn", ())])
    def test_the_route_has_the_place(self, tmp_path, provider, place):
        vpn, _ = self._load(
            tmp_path, self.NAMED.replace("mullvad", provider)
            + 'exits = { malmo = { country = "Sweden", city = "Malmö" } }\nhost_exits = { se = "malmo" }\n',
        )
        assert vpn.exits == {"malmo": {"country": "Sweden", "city": "Malmö"}}
        for part in ("browser", "web_fetch", "feeds"):
            assert vpn.route(part).exits == (("malmo", place),)

    @pytest.mark.parametrize("line,kept", [("", False), ("owned_only = false\n", False), ("owned_only = true\n", True)])
    def test_owned_only_reaches_every_route(self, tmp_path, line, kept):
        vpn, problems = self._load(tmp_path, self.NAMED + self.EXITS + line)
        assert vpn.owned_only is kept and problems == [] and vpn.problem() is None
        assert {vpn.route(part).owned_only for part in ("browser", "web_fetch", "feeds")} == {kept}

    @pytest.mark.parametrize("raw", ['"false"', '"true"', '""', "0", "1", "[]", "{}"])
    def test_owned_only_that_is_no_boolean_is_on(self, tmp_path, raw):
        """Off would use rented servers for somebody who may have asked for the opposite."""
        vpn, problems = self._load(tmp_path, self.NAMED + f"owned_only = {raw}\n")
        assert vpn.owned_only is True
        ((kind, path, message),) = problems
        assert (kind, path) == ("discarded", "owned_only") and "using true" in message

    def test_owned_only_needs_the_provider_that_says_who_owns_a_server(self, tmp_path):
        for named in (self.NAMED.replace("mullvad", "nordvpn"), self.CUSTOM):
            vpn, problems = self._load(tmp_path, named + "owned_only = true\n")
            assert vpn.owned_only is True
            key, message = vpn.problem_and_key()
            assert key == "owned_only" and "needs provider mullvad" in message
            assert [kind for kind, *_ in problems] == ["warning"]
            vpn, _ = self._load(tmp_path, named + "owned_only = false\n")
            assert vpn.problem() is None
        vpn, _ = self._load(tmp_path, 'enabled = true\nprovider = "nordvpn"\nowned_only = true\n')
        assert vpn.problem_and_key()[0] == "address"

    def test_a_host_that_is_no_host_is_dropped(self, tmp_path):
        vpn, problems = self._load(
            tmp_path,
            self.NAMED + self.EXITS + 'host_exits = { "https://a.example" = "malmo", "*" = "malmo", pl = "malmo" }\n',
        )
        assert vpn.host_exits == {"pl": "malmo"}
        assert [(kind, path) for kind, path, _ in problems] == [("discarded", "host_exits")] * 2
        assert "https://a.example" in problems[0][2]

    @pytest.mark.parametrize("raw,kept", [
        ('"oslo2"', "oslo2"), ('"Oslo"', ""), ('""', ""), ("3", ""), ('["malmo"]', ""),
    ])
    def test_a_host_naming_no_exit_is_kept(self, tmp_path, raw, kept):
        """Dropped, it would leave from the default exit."""
        vpn, problems = self._load(tmp_path, self.NAMED + self.EXITS + f"host_exits = {{ pl = {raw} }}\n")
        assert vpn.host_exits == {"pl": kept}
        assert [(kind, path) for kind, path, _ in problems] == [("discarded", "host_exits")]
        assert "'pl'" in problems[0][2] and vpn.problem() is None

    def test_a_host_without_its_quotes_is_named(self, tmp_path):
        vpn, problems = self._load(tmp_path, self.NAMED + self.EXITS + 'host_exits.gov.pl = "malmo"\n')
        assert vpn.host_exits == {}
        assert [(kind, path) for kind, path, _ in problems] == [("discarded", "host_exits")]
        assert "quoted" in problems[0][2]

    @pytest.mark.parametrize("other,kept,said", [("malmo", "malmo", 0), ("oslo", "", 1)])
    def test_one_host_written_twice(self, tmp_path, other, kept, said):
        vpn, problems = self._load(
            tmp_path, self.NAMED + self.EXITS + f'host_exits = {{ pl = "malmo", "*.pl" = "{other}" }}\n',
        )
        assert vpn.host_exits == {"pl": kept}
        assert [(kind, path) for kind, path, _ in problems] == [("discarded", "host_exits")] * said

    @pytest.mark.parametrize("name", ["exits", "host_exits"])
    @pytest.mark.parametrize("raw", ['"malmo"', "[]", "3"])
    def test_a_table_that_is_none_is_refused(self, tmp_path, name, raw):
        vpn, problems = self._load(tmp_path, self.NAMED + f"{name} = {raw}\n")
        assert getattr(vpn, name) == {}
        assert ("discarded", name) in [(kind, path) for kind, path, _ in problems]

    def test_another_provider_keeps_both_and_its_reads_fail(self, tmp_path):
        vpn, problems = self._load(
            tmp_path,
            self.NAMED.replace("mullvad", "nordvpn") + self.EXITS + 'host_exits = { pl = "malmo", uk = "default" }\n',
        )
        assert list(vpn.exits) == ["malmo", "oslo"] and vpn.host_exits == {"pl": "malmo", "uk": "default"}
        assert [(kind, path) for kind, path, _ in problems] == [("discarded", "exits"), ("discarded", "host_exits")]
        assert all("provider" in message for *_, message in problems)
        assert vpn.problem() is None
        route = vpn.route("browser")
        assert route.exits == (("malmo", ()), ("oslo", ()))
        assert route.host_exits == (("pl", ""), ("uk", ""))

    @pytest.mark.parametrize("body", [
        'exits = {{ malmo = ["{key}"] }}', 'exits = {{ "{key}" = ["se-mma-wg-101"] }}', 'exits = {{ malmo = "{key}" }}',
        'exits = {{ malmo = {{ country = "{key}" }} }}', 'exits = {{ malmo = {{ country = "Sweden", "{key}" = "a" }} }}',
        'host_exits = {{ pl = "{key}" }}', 'host_exits = {{ "{key}" = "default" }}', 'host_exits = {{ "{key}" = {{ a = 1 }} }}',
    ])
    def test_a_key_in_an_exit_is_repeated_nowhere(self, tmp_path, caplog, body):
        key = "k" * 43 + "="
        vpn, problems = self._load(tmp_path, self.NAMED + body.format(key=key) + "\n")
        assert problems
        assert key not in f"{problems} {vpn} {vpn.route('browser')} {caplog.text}"

    def test_the_written_document_is_left_alone(self):
        from istota.config import config_from_document

        document = {"vpn": {"provider": "mullvad", "exits": {"malmo": ["bad"]}, "host_exits": {"*.PL": "malmo"}}}
        document["vpn"]["exits"]["oslo"] = place = {"country": " Norway "}
        vpn = config_from_document(document).vpn
        assert vpn.exits == {"malmo": [], "oslo": {"country": "Norway", "city": ""}} and vpn.host_exits == {"pl": "malmo"}
        assert place == {"country": " Norway "}
        assert document["vpn"]["exits"] == {"malmo": ["bad"], "oslo": place} and document["vpn"]["host_exits"] == {"*.PL": "malmo"}

    def test_a_document_checked_without_a_file_is_settled_too(self):
        from istota.config import config_from_document

        vpn = config_from_document({"vpn": {"hosts": ["Example.com"], "countries": "Poland"}}).vpn
        assert vpn.hosts == ["example.com"] and vpn.emptied_exits == ("countries",)


class TestTheExampleDocumentsEveryLiveSection:
    """Six live `Config` sections were in `config.example.toml` nowhere at all.

    A field an operator cannot learn about is a field nobody sets, and the
    example is the only place several of these are described — `[devbox]` and
    `[browser]` gate whole containers, and `[brain.native.web_fetch]` is
    the one tool that leaves the sandbox's network namespace.

    Shaped after `test_config_native_session_log.py`'s own guard, which is
    where this idea already worked: walk the dataclass, require a commented
    assignment per field inside the block.

    Three guards, deliberately apart, one question each. This one holds six
    hand-picked blocks to a commented assignment for every field, the strictest
    of the three. `tests/test_config_section_coverage.py` holds the whole tree
    to the section. `tests/test_config_field_coverage.py` (ISSUE-438) holds the
    whole tree to the field.
    """

    EXAMPLE = Path(__file__).resolve().parent.parent / "config" / "config.example.toml"

    SECTIONS = [
        ("caldav", "CaldavConfig"),
        ("location", "LocationReceiverConfig"),
        ("memory_search", "MemorySearchConfig"),
        ("devbox", "DevboxConfig"),
        ("browser", "BrowserConfig"),
        ("vpn", "VpnConfig"),
        ("transcription", "TranscriptionConfig"),
        ("brain.native.web_fetch", "WebFetchConfig"),
    ]

    @pytest.mark.parametrize("header,dataclass_name", SECTIONS)
    def test_every_field_appears_in_the_commented_block(self, header, dataclass_name):
        import dataclasses
        import re

        from istota import config as config_module

        target = getattr(config_module, dataclass_name)

        text = self.EXAMPLE.read_text()
        marker = f"# [{header}]"
        assert marker in text, f"[{header}] is documented nowhere in the example"

        block = text.split(marker, 1)[1]
        # Up to the next section header, commented or live.
        block = re.split(r"^(?:# )?\[", block, maxsplit=1, flags=re.M)[0]

        missing = [
            f.name for f in dataclasses.fields(target)
            if f"{header}.{f.name}" not in config_module._NOT_CONFIGURATION
            and not re.search(rf"^#\s*{f.name}\s*=", block, re.M)
        ]
        assert not missing, (
            f"[{header}] documents no {missing}. They are settable and there is "
            "no way to learn they exist."
        )

    def test_the_example_still_loads(self, tmp_path, monkeypatch):
        """The blocks above are commented, so this is the claim they cannot
        break — and it was asserted by nothing: the one existing test parses
        the file with `tomli` and never hands it to the loader."""
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))

        config = load_config(self.EXAMPLE)

        assert isinstance(config, Config)
        assert config.bot_name


class TestTranscription:
    def _load(self, tmp_path, written):
        path = tmp_path / "config.toml"
        path.write_text(f"[transcription]\nmodel = {written}\n")
        return load_config(path).transcription

    def test_the_default(self):
        assert Config().transcription.model == "cohere-2b"

    @pytest.mark.parametrize("model", ["cohere-nano", "", "org/repo/model-Q8_0.gguf"])
    def test_a_model_or_none(self, tmp_path, model):
        settings = self._load(tmp_path, f'"{model}"')
        assert (settings.model, settings.problem()) == (model, None)

    def test_a_malformed_id_loads_and_is_a_problem(self, tmp_path, caplog):
        """A daemon that does not start would be worse than one that does not
        transcribe."""
        settings = self._load(tmp_path, '"whisper-small"')
        assert "[transcription] model" in settings.problem()
        assert "whisper-small" in caplog.text


class TestConfigToplevelKeyOrdering:
    """Regression: a table header in the rendered config or example file must
    not appear above top-level keys, or those keys get parsed as members of
    the table (TOML rule). This bit us once — `[brain]` placed above
    `db_path` in the Ansible template silently nested `db_path` under
    `brain`, causing the scheduler to fall back to the default DB path and
    log "unable to open database file" forever.
    """

    def test_example_config_db_path_at_root(self, tmp_path, monkeypatch):
        """Loading config/config.example.toml must yield root-level db_path,
        temp_dir, skills_dir — not nested under any table."""
        import tomli
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "no_admins"))
        example = Path(__file__).resolve().parent.parent / "config" / "config.example.toml"
        with open(example, "rb") as f:
            data = tomli.load(f)
        # These must be at the root, not under [brain] or any other table.
        for key in ("db_path", "temp_dir", "skills_dir", "workspace_path"):
            assert key in data, f"{key} not at root in config.example.toml"
        # And they must NOT be inside the brain table.
        if "brain" in data:
            for key in ("db_path", "temp_dir", "skills_dir", "workspace_path"):
                assert key not in data["brain"], (
                    f"{key} ended up under [brain] — table header is positioned wrong"
                )


def test_config_example_carries_no_retired_user_briefings():
    """`[users.X.briefings]` is retired, so the example does not teach it."""
    import tomllib

    example = Path(__file__).resolve().parent.parent / "config" / "config.example.toml"
    parsed = tomllib.loads(example.read_text())
    for user_id, user in parsed["users"].items():
        assert "briefings" not in user, user_id


class TestApplyUserResources:
    """`_apply_user_resources` overlays DB resource rows onto loaded UserConfig.

    The runtime invariant is: every resource the operator has provisioned —
    whether via TOML or via `istota resource ensure` / web UI — appears in
    ``config.users[uid].resources`` so existing call sites (executor merge,
    webhook_receiver, money/feeds loaders, secrets_store import) work
    uniformly. DB rows win when the (type, path) pair matches a TOML row.
    """

    def _write_minimal_config(self, tmp_path: Path, db_path: Path) -> Path:
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{db_path}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
        )
        return cfg

    def test_db_resource_appears_in_user_config(self, tmp_path, monkeypatch):
        from istota import db

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            db.add_user_resource(
                conn, user_id="alice", resource_type="folder",
                resource_path="/Docs", display_name="Docs",
                extras={"meta_key": "meta-val", "meta_count": 75},
            )
        cfg_path = self._write_minimal_config(tmp_path, db_path)
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg_path)
        resources = config.users["alice"].resources
        folders = [r for r in resources if r.type == "folder"]
        assert len(folders) == 1
        assert folders[0].extra == {"meta_key": "meta-val", "meta_count": 75}
        assert folders[0].name == "Docs"

    def test_db_row_dedupes_against_matching_toml_row(self, tmp_path, monkeypatch):
        # Same (type, path): DB row replaces TOML row. Without dedupe the
        # executor would see two ResourceConfig entries for one logical
        # resource and double-count.
        from istota import db

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            db.add_user_resource(
                conn, user_id="alice", resource_type="folder",
                resource_path="/Docs", display_name="Docs (DB)",
                extras={"meta_key": "from-db"},
            )
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{db_path}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
            "\n[[users.alice.resources]]\n"
            'type = "folder"\n'
            'path = "/Docs"\n'
            'name = "Docs (TOML)"\n'
            'meta_key = "from-toml"\n'
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg)
        resources = config.users["alice"].resources
        folders = [r for r in resources if r.type == "folder"]
        assert len(folders) == 1
        # DB wins because once the row exists, operators expect it to be
        # authoritative — same precedence as user_profiles.
        assert folders[0].extra["meta_key"] == "from-db"
        assert folders[0].name == "Docs (DB)"

    def test_distinct_paths_keep_both_resources(self, tmp_path, monkeypatch):
        # Two folders with different paths must coexist — dedupe is keyed on
        # (type, path), not type alone.
        from istota import db

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            db.add_user_resource(
                conn, user_id="alice", resource_type="folder",
                resource_path="/Documents", display_name="Docs",
            )
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{db_path}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
            "\n[[users.alice.resources]]\n"
            'type = "folder"\n'
            'path = "/Pictures"\n'
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg)
        folders = sorted(
            (r.path for r in config.users["alice"].resources if r.type == "folder")
        )
        assert folders == ["/Documents", "/Pictures"]

    def test_synthesises_user_when_only_db_row_exists(self, tmp_path, monkeypatch):
        # A user with no TOML stanza but a DB resource row must still be
        # reachable through config.users[uid].resources. Mirrors the
        # _apply_user_profiles pattern for synthesised UserConfigs.
        from istota import db

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            db.add_user_resource(
                conn, user_id="bob", resource_type="folder",
                resource_path="/Bob", display_name="Bob's folder",
            )
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{db_path}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg)
        assert "bob" in config.users
        assert any(r.type == "folder" and r.path == "/Bob"
                   for r in config.users["bob"].resources)

    def test_missing_db_does_not_fail_load(self, tmp_path, monkeypatch):
        # Same best-effort contract as _apply_user_profiles: callers like
        # `istota init` run before the DB exists.
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{tmp_path / "does-not-exist.db"}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
            "\n[[users.alice.resources]]\n"
            'type = "folder"\n'
            'path = "/x"\n'
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg)
        assert any(r.type == "folder" for r in config.users["alice"].resources)


class TestApplyUserBriefings:
    """`_apply_user_briefings` overlays DB briefing rows onto loaded UserConfig.

    DB row replaces the matching TOML briefing by ``name``; new DB rows are
    added on top. Disabled rows drop the matching TOML name without
    scheduling a replacement, so the web UI can mute a TOML-templated
    briefing without re-templating.
    """

    def _write_minimal_config(self, tmp_path: Path, db_path: Path) -> Path:
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{db_path}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
        )
        return cfg

    def test_db_briefing_appears_in_user_config(self, tmp_path, monkeypatch):
        from istota import db, user_briefings

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        user_briefings.ensure_briefing(
            db_path, user_id="alice", name="morning",
            cron="0 7 * * 1-5", conversation_token="tok123",
            output="talk", components={"calendar": True},
        )
        cfg_path = self._write_minimal_config(tmp_path, db_path)
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg_path)
        briefings = config.users["alice"].briefings
        assert len(briefings) == 1
        assert briefings[0].name == "morning"
        assert briefings[0].cron == "0 7 * * 1-5"
        assert briefings[0].components == {"calendar": True}

    def test_db_row_replaces_matching_toml_row(self, tmp_path, monkeypatch):
        from istota import db, user_briefings

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        user_briefings.ensure_briefing(
            db_path, user_id="alice", name="morning",
            cron="0 8 * * *", conversation_token="db-room",
            output="talk", components={"calendar": True},
        )
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{db_path}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
            "\n[[users.alice.briefings]]\n"
            'name = "morning"\n'
            'cron = "0 7 * * *"\n'
            'conversation_token = "toml-room"\n'
            'output = "talk"\n'
            "[users.alice.briefings.components]\n"
            "todos = true\n"
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg)
        briefings = config.users["alice"].briefings
        assert len(briefings) == 1
        # DB wins
        assert briefings[0].cron == "0 8 * * *"
        assert briefings[0].conversation_token == "db-room"

    def test_a_config_only_name_is_not_scheduled(self, tmp_path, monkeypatch):
        from istota import db, user_briefings

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        user_briefings.ensure_briefing(
            db_path, user_id="alice", name="evening",
            cron="0 19 * * *", conversation_token="t", output="talk",
        )
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{db_path}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
            "\n[[users.alice.briefings]]\n"
            'name = "morning"\n'
            'cron = "0 7 * * *"\n'
            'conversation_token = "t"\n'
            'output = "talk"\n'
            "[users.alice.briefings.components]\n"
            "calendar = true\n"
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg)
        names = {b.name for b in config.users["alice"].briefings}
        # The TOML entry waits for the one-time import; only rows are scheduled.
        assert names == {"evening"}

    def test_disabled_db_row_drops_toml_briefing(self, tmp_path, monkeypatch):
        # Operator can mute a TOML-templated briefing via the web UI by
        # toggling the row off. Without this the TOML would resurrect it.
        from istota import db, user_briefings

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        user_briefings.ensure_briefing(
            db_path, user_id="alice", name="morning",
            cron="0 7 * * *", conversation_token="t", output="talk",
            enabled=False,
        )
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{db_path}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
            "\n[[users.alice.briefings]]\n"
            'name = "morning"\n'
            'cron = "0 7 * * *"\n'
            'conversation_token = "t"\n'
            'output = "talk"\n'
            "[users.alice.briefings.components]\n"
            "calendar = true\n"
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg)
        assert config.users["alice"].briefings == []

    def test_missing_db_does_not_fail_load(self, tmp_path, monkeypatch):
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{tmp_path / "does-not-exist.db"}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg)
        assert "alice" in config.users


class TestConfigAuthoredBriefingBlocks:
    """Config-authored rich ``[[briefings.blocks]]`` thread through config load.

    ``blocks`` is an in-memory-only field: parsed from TOML, re-attached to the
    surviving (DB-shadowed) entry in ``_apply_user_briefings``, and never
    persisted to ``briefing_configs``.
    """

    _BLOCKS_TOML = (
        "\n[[users.alice.briefings]]\n"
        'name = "morning"\n'
        'cron = "0 7 * * *"\n'
        'output = "email"\n'
        "\n[[users.alice.briefings.blocks]]\n"
        'title = "World News"\n'
        'directive = "neutral"\n'
        'render_mode = "synthesis"\n'
        "options = { story_count = 5 }\n"
        "\n[[users.alice.briefings.blocks.sources]]\n"
        'kind = "rss"\n'
        "config = { lookback_hours = 24 }\n"
        "\n[[users.alice.briefings.blocks.sources]]\n"
        'kind = "browse"\n'
        'config = { preset = "ap" }\n'
    )

    def test_parse_user_data_populates_blocks(self, tmp_path, monkeypatch):
        # Parsed into the one-time import seeds, blocks intact.
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{tmp_path / "does-not-exist.db"}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
            + self._BLOCKS_TOML
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg)
        assert config.users["alice"].briefings == []
        briefings = config.users["alice"].legacy_briefing_seeds
        assert len(briefings) == 1
        blocks = briefings[0].blocks
        assert len(blocks) == 1
        assert blocks[0]["title"] == "World News"
        assert blocks[0]["options"] == {"story_count": 5}
        kinds = [s["kind"] for s in blocks[0]["sources"]]
        assert kinds == ["rss", "browse"]

    def test_blocks_reattached_to_db_shadowed_entry(self, tmp_path, monkeypatch):
        from istota import db, user_briefings

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        # A briefing_configs row (as import_from_user_configs would seed) claims
        # the name — the TOML briefing is dropped, but its blocks must ride on
        # the surviving DB-sourced entry.
        user_briefings.ensure_briefing(
            db_path, user_id="alice", name="morning",
            cron="0 7 * * *", conversation_token="", output="email",
        )
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{db_path}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
            + self._BLOCKS_TOML
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        config = load_config(cfg)
        briefings = config.users["alice"].briefings
        assert len(briefings) == 1
        assert briefings[0].from_db is True
        assert [b["title"] for b in briefings[0].blocks] == ["World News"]

    def test_blocks_not_persisted_to_framework_db(self, tmp_path, monkeypatch):
        # The framework briefing_configs row is byte-unchanged by blocks —
        # ensure_briefing equality is a no-op regardless of blocks.
        from istota import db, user_briefings

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        user_briefings.ensure_briefing(
            db_path, user_id="alice", name="morning",
            cron="0 7 * * *", conversation_token="", output="email",
        )
        # Re-run with the same schedule/delivery → noop; blocks live only in
        # config, never reach the row.
        _, state2 = user_briefings.ensure_briefing(
            db_path, user_id="alice", name="morning",
            cron="0 7 * * *", conversation_token="", output="email",
        )
        assert state2 == "noop"
        row = user_briefings.list_briefings(db_path)[0]
        assert "__blocks__" not in row.components
        assert "blocks" not in row.components

    def test_blocks_survive_get_briefings_for_user(self, tmp_path):
        # get_briefings_for_user returns briefings verbatim (no component
        # expansion); config-authored blocks pass through untouched.
        from istota.config import (
            Config,
            UserConfig,
        )
        from istota.skills.briefing import get_briefings_for_user

        briefing = BriefingConfig(
            name="morning", cron="0 7 * * *",
            blocks=[{"title": "News", "sources": [{"kind": "rss", "config": {}}]}],
        )
        config = Config(
            db_path=tmp_path / "istota.db",
            workspace_path=tmp_path / "mount",
            users={"alice": UserConfig(briefings=[briefing])},
        )
        result = get_briefings_for_user(config, "alice")
        assert len(result) == 1
        assert [b["title"] for b in result[0].blocks] == ["News"]


class TestDisabledModules:
    """Phase 1 of the modules / connected services refactor."""

    def test_user_config_default_empty(self):
        assert UserConfig().disabled_modules == []

    def test_parsed_from_toml(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text(
            '[users.alice]\n'
            'display_name = "Alice"\n'
            'disabled_modules = ["feeds", "money"]\n'
        )
        cfg = load_config(p)
        assert cfg.users["alice"].disabled_modules == ["feeds", "money"]

    def test_is_module_enabled_default_on(self):
        cfg = Config()
        cfg.users["alice"] = UserConfig()
        assert cfg.is_module_enabled("alice", "feeds") is True
        assert cfg.is_module_enabled("alice", "money") is True
        assert cfg.is_module_enabled("alice", "location") is True

    def test_is_module_enabled_unknown_user_default_on(self):
        cfg = Config()
        # No users configured at all — default-on still applies (docker
        # auto-seeding flow can hit this path before profiles are written).
        assert cfg.is_module_enabled("ghost", "feeds") is True

    def test_is_module_enabled_disabled_for_user(self):
        cfg = Config()
        cfg.users["alice"] = UserConfig(disabled_modules=["feeds"])
        assert cfg.is_module_enabled("alice", "feeds") is False
        assert cfg.is_module_enabled("alice", "money") is True

    def test_is_module_enabled_false_when_dependency_missing(self, monkeypatch):
        """A module whose optional install extra is absent is unavailable —
        hidden from the web UI and skipped by the scheduler — so a lean install
        (e.g. `local` without the money extra) shows no broken Money tab."""
        from istota import modules

        monkeypatch.setitem(
            modules.MODULE_DEPENDENCIES, "money", ("a_pkg_not_installed_zzz",),
        )
        monkeypatch.setattr(modules, "_AVAILABILITY_CACHE", {})
        cfg = Config()
        cfg.users["alice"] = UserConfig()
        assert cfg.is_module_enabled("alice", "money") is False
        # A module with its deps present is unaffected.
        assert cfg.is_module_enabled("alice", "feeds") is True

    def test_module_available_true_when_no_deps_declared(self, monkeypatch):
        from istota import modules

        monkeypatch.setattr(modules, "_AVAILABILITY_CACHE", {})
        assert modules.module_available("feeds") is True

    def test_is_module_enabled_unknown_module(self):
        # Unknown module names are never "enabled" — guard against typos
        # leaking into user-supplied data.
        cfg = Config()
        cfg.users["alice"] = UserConfig()
        assert cfg.is_module_enabled("alice", "ghost") is False

    def test_is_module_enabled_reads_live_db_row(self, tmp_path):
        # Cross-process scenario: web_app writes user_profiles.disabled_modules
        # via the settings UI; the scheduler (its own Config instance) must
        # pick up the new value on the next is_module_enabled call without
        # any reload. The in-memory UserConfig deliberately disagrees with
        # the DB row to prove the DB is consulted, not the in-memory copy.
        from istota import db, user_profiles

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        user_profiles.ensure_profile(db_path, "alice", display_name="Alice")

        cfg = Config()
        cfg.db_path = db_path
        cfg.users["alice"] = UserConfig(disabled_modules=["feeds"])  # stale in-memory

        # DB row has feeds enabled (default empty list) — DB wins.
        assert cfg.is_module_enabled("alice", "feeds") is True

        # External writer disables money in the DB; next call reflects it.
        user_profiles.update_profile(db_path, "alice", disabled_modules=["money"])
        assert cfg.is_module_enabled("alice", "money") is False
        assert cfg.is_module_enabled("alice", "feeds") is True

    def test_is_module_enabled_falls_back_when_no_db_row(self, tmp_path):
        # A user with no user_profiles row (e.g. mid-init, before auto-seed)
        # falls back to the in-memory UserConfig.disabled_modules list.
        from istota import db

        db_path = tmp_path / "test.db"
        db.init_db(db_path)

        cfg = Config()
        cfg.db_path = db_path
        cfg.users["alice"] = UserConfig(disabled_modules=["feeds"])
        assert cfg.is_module_enabled("alice", "feeds") is False


class TestCleanupObsoleteResources:
    """db.cleanup_obsolete_resources removes retired resource types."""

    def test_drops_retired_types(self, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            for rtype in ("feeds", "money", "monarch", "moneyman", "karakeep", "overland"):
                db.add_user_resource(
                    conn, user_id="alice", resource_type=rtype,
                    resource_path=rtype, display_name=f"{rtype} display",
                )
            db.add_user_resource(
                conn, user_id="alice", resource_type="folder",
                resource_path="/Docs", display_name="Docs",
            )
        removed = db.cleanup_obsolete_resources(db_path)
        assert removed == 6
        with db.get_db(db_path) as conn:
            rows = db.get_user_resources(conn, "alice")
        assert [r.resource_type for r in rows] == ["folder"]

    def test_idempotent(self, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            db.add_user_resource(
                conn, user_id="alice", resource_type="folder",
                resource_path="/Docs", display_name="Docs",
            )
        # Second run is a no-op — operators can leave the call wired into
        # startup without worrying about duplicate work.
        assert db.cleanup_obsolete_resources(db_path) == 0
        assert db.cleanup_obsolete_resources(db_path) == 0

    def test_missing_db_is_noop(self, tmp_path):
        from istota import db
        # Mirrors the best-effort contract used by _apply_user_profiles —
        # callers like `istota init` may run before the DB exists.
        assert db.cleanup_obsolete_resources(tmp_path / "no.db") == 0

    def test_load_config_runs_cleanup(self, tmp_path, monkeypatch):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            db.add_user_resource(
                conn, user_id="alice", resource_type="overland",
                resource_path="overland", display_name="GPS",
                extras={"ingest_token": "tok-xyz"},
            )

        cfg = tmp_path / "config.toml"
        cfg.write_text(
            f'db_path = "{db_path}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            "\n[users.alice]\n"
            'display_name = "Alice"\n'
        )
        monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "x" * 64)
        config = load_config(cfg)

        # The retired row no longer surfaces in the in-memory resources
        # list (the load_config-time filter caught it).
        assert all(r.type != "overland" for r in config.users["alice"].resources)

        # And the row is gone from the DB.
        with db.get_db(db_path) as conn:
            rows = db.get_user_resources(conn, "alice")
        assert all(r.resource_type != "overland" for r in rows)

        # The credential was migrated into the secrets table during the
        # same load — webhook_receiver.reload_config picks it up from there.
        from istota.credentials import store as secrets_store
        assert secrets_store.get_secret(
            db_path, "alice", "overland", "ingest_token",
        ) == "tok-xyz"


class TestCleanupSunsetResources:
    """The Resources sunset retires calendar/email_folder/notes_folder
    (cleaned unconditionally). todo_file/reminders_file survive as deprecated
    overrides (read by the legacy briefing fetchers) and are never auto-cleaned."""

    def test_drops_sunset_obsolete_types(self, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            for rtype in ("calendar", "email_folder", "notes_folder"):
                db.add_user_resource(
                    conn, user_id="alice", resource_type=rtype,
                    resource_path=f"/{rtype}", display_name=rtype,
                )
            db.add_user_resource(
                conn, user_id="alice", resource_type="folder",
                resource_path="/Docs", display_name="Docs",
            )
        removed = db.cleanup_obsolete_resources(db_path)
        assert removed == 3
        with db.get_db(db_path) as conn:
            rows = db.get_user_resources(conn, "alice")
        assert [r.resource_type for r in rows] == ["folder"]

    def test_todo_file_reminders_file_not_auto_cleaned(self, tmp_path):
        """todo_file/reminders_file are deprecated overrides, not obsolete —
        they survive cleanup so a user on the legacy path keeps their file."""
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            db.add_user_resource(
                conn, user_id="alice", resource_type="todo_file",
                resource_path="Users/alice/shared/TASKS.md", display_name="Tasks",
            )
            db.add_user_resource(
                conn, user_id="alice", resource_type="reminders_file",
                resource_path="Users/alice/shared/REMINDERS.md",
            )
        removed = db.cleanup_obsolete_resources(db_path)
        assert removed == 0
        with db.get_db(db_path) as conn:
            rows = db.get_user_resources(conn, "alice")
        assert sorted(r.resource_type for r in rows) == ["reminders_file", "todo_file"]


class TestResourceConfigGrepGuard:
    """After the Resources sunset, ResourceConfig has no base_url/api_key
    fields (credentials live in extra/secrets). Guards against drift."""

    def test_no_base_url_or_api_key_attributes(self):
        from istota.config import ResourceConfig
        rc = ResourceConfig(type="folder", path="/x")
        assert not hasattr(rc, "base_url")
        assert not hasattr(rc, "api_key")
        # Credentials flow through extra, not flat fields.
        rc2 = ResourceConfig(
            type="folder", path="/x",
            extra={"base_url": "https://k.example", "api_key": "secret"},
        )
        assert rc2.extra["base_url"] == "https://k.example"
        assert rc2.extra["api_key"] == "secret"


class TestBriefingEmailHtmlFor:
    """Config.briefing_email_html_for — per-user HTML briefing email preference."""

    def test_defaults_on(self):
        cfg = Config(users={"carol": UserConfig()})
        assert cfg.briefing_email_html_for("carol") is True

    def test_unknown_user_defaults_on(self):
        cfg = Config(users={})
        assert cfg.briefing_email_html_for("nobody") is True

    def test_opt_out(self):
        cfg = Config(users={"carol": UserConfig(briefing_email_html=False)})
        assert cfg.briefing_email_html_for("carol") is False


class TestValidateForgeClis:
    """`_validate_forge_clis` runs inside every `load_config`, which means the
    daemon, the web app, the webhook receiver, every CLI invocation, and every
    host-side skill CLI the skill proxy spawns *per call*.

    These tests pin the two properties that must survive its reduction onto the
    doctor registry: which deployment shapes warn at all, and that none of them
    spawns a subprocess to find out. They are written to pass against both the
    original implementation and the reduced one — an equivalence test that only
    passes after the change is just a test of the new code.
    """

    @staticmethod
    def _warnings(caplog, config):
        from istota.config import _validate_forge_clis

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            _validate_forge_clis(config)
        return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]

    @staticmethod
    def _dev(tmp_path, **overrides):
        repos = tmp_path / "repos"
        repos.mkdir(exist_ok=True)
        fields = {
            "enabled": True,
            "repos_dir": str(repos),
            "gitlab_token": "NOT-A-REAL-TOKEN-" + "x" * 12,
            "gh_bin_path": str(tmp_path / "nowhere" / "gh"),
            "glab_bin_path": str(tmp_path / "nowhere" / "glab"),
        }
        fields.update(overrides)
        return DeveloperConfig(**fields)

    def test_skill_disabled_is_silent(self, caplog, tmp_path):
        config = Config(developer=DeveloperConfig(enabled=False))
        assert self._warnings(caplog, config) == []

    def test_enabled_without_repos_dir_is_silent(self, caplog, tmp_path):
        config = Config(developer=self._dev(tmp_path, repos_dir=""))
        assert self._warnings(caplog, config) == []

    def test_enabled_with_repos_dir_but_no_token_is_silent(self, caplog, tmp_path):
        """A skill that is not wired is not a failure. Without this gate a
        tokenless developer deployment goes from silent to alerting."""
        config = Config(developer=self._dev(tmp_path, gitlab_token="", github_token=""))
        assert self._warnings(caplog, config) == []

    def test_token_with_a_missing_binary_warns_naming_both(self, caplog, tmp_path):
        config = Config(developer=self._dev(tmp_path))
        messages = " ".join(self._warnings(caplog, config))
        assert str(tmp_path / "nowhere" / "gh") in messages
        assert str(tmp_path / "nowhere" / "glab") in messages

    def test_token_with_present_binaries_does_not_warn_about_them(self, caplog, tmp_path):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        for name in ("gh", "glab"):
            path = bindir / name
            path.write_text("#!/bin/sh\nexit 0\n")
            path.chmod(0o755)
        config = Config(
            developer=self._dev(
                tmp_path,
                gh_bin_path=str(bindir / "gh"),
                glab_bin_path=str(bindir / "glab"),
            )
        )
        messages = " ".join(self._warnings(caplog, config))
        assert "does not exist" not in messages
        assert "not found" not in messages

    def test_delivers_only_the_three_facts_it_owned(self, caplog, tmp_path):
        """The registry has grown three other checks. This path runs once per
        *call* in a skill CLI, so a warning from here repeats for as long as the
        condition holds; the boot run and the hourly sweep say each one once."""
        config = Config(developer=self._dev(tmp_path))
        messages = " ".join(self._warnings(caplog, config))
        assert "forge_config_drift" not in messages
        assert "forge_wrapper_shadowing" not in messages
        assert "security.skill_proxy:" not in messages

    def test_proxy_off_with_tokens_warns_about_the_posture(self, caplog, tmp_path):
        from istota.config import SecurityConfig

        config = Config(
            developer=self._dev(tmp_path),
            security=SecurityConfig(skill_proxy_enabled=False),
        )
        messages = " ".join(self._warnings(caplog, config))
        assert "readable by anything else the task runs" in messages

    def test_proxy_off_without_tokens_is_silent_about_the_posture(self, caplog, tmp_path):
        from istota.config import SecurityConfig

        config = Config(
            developer=self._dev(tmp_path, gitlab_token="", github_token=""),
            security=SecurityConfig(skill_proxy_enabled=False),
        )
        messages = " ".join(self._warnings(caplog, config))
        assert "readable by anything else" not in messages

    def test_unmatched_permit_warns_naming_the_entry(self, caplog, tmp_path):
        config = Config(developer=self._dev(tmp_path, forge_cli_permit=["gh not-a-real-verb"]))
        messages = " ".join(self._warnings(caplog, config))
        assert "not-a-real-verb" in messages

    def test_spawns_no_subprocess(self, caplog, tmp_path, monkeypatch):
        """The whole reason `run_checks` takes `probe`. Five `--version` spawns
        per skill-CLI invocation is not a refactor.

        Counted with a spy, not asserted by raising: `_validate_forge_clis`
        wraps the call in `except Exception` so a raising stub is swallowed into
        a "forge CLI validation failed" warning and the test passes regardless.
        That warning is asserted absent for the same reason.
        """
        import subprocess

        from istota.config import _validate_forge_clis

        spawns = []

        def _spy(*args, **kwargs):
            spawns.append(args[0] if args else kwargs.get("args"))
            raise OSError("no subprocesses in this test")

        monkeypatch.setattr(subprocess, "run", _spy)
        monkeypatch.setattr(subprocess, "Popen", _spy)
        monkeypatch.setattr(subprocess, "check_output", _spy)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            _validate_forge_clis(Config(developer=self._dev(tmp_path)))
        assert spawns == [], f"config load spawned: {spawns}"
        assert not any(
            "forge CLI validation failed" in r.getMessage() for r in caplog.records
        ), "the run raised and was swallowed, so the spawn assertion proved nothing"

    def test_a_resolvable_fallback_no_longer_warns_here(self, caplog, tmp_path):
        """The one deliberate narrowing against the old behaviour.

        The old code checked the *configured* path directly, so a `config.toml`
        naming a stale path warned even when resolution fell back successfully —
        the `30bb7c83` shape. That condition is now reported by
        `developer.forge_config_drift`, which the boot run and the hourly sweep
        deliver; this per-call path stays quiet about it.
        """
        bindir = tmp_path / "bin"
        bindir.mkdir()
        real = bindir / "gh"
        real.write_text("#!/bin/sh\nexit 0\n")
        real.chmod(0o755)
        monkeypatch_path = str(bindir)

        import os

        from istota.config import _validate_forge_clis

        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = monkeypatch_path + os.pathsep + old_path
        try:
            # gh_bin_path left at the dataclass default, which does not exist;
            # resolution falls through to the `gh` now on PATH.
            config = Config(
                developer=self._dev(tmp_path, gh_bin_path="/usr/local/bin/gh")
            )
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                _validate_forge_clis(config)
            messages = " ".join(r.getMessage() for r in caplog.records)
        finally:
            os.environ["PATH"] = old_path
        assert "forge_binaries.gh" not in messages
        assert "forge_config_drift" not in messages

    def test_never_raises(self, tmp_path):
        """It is on the config-load path; an exception there is an outage."""
        from istota.config import _validate_forge_clis

        broken = self._dev(tmp_path)
        broken.forge_cli_permit = None  # a shape nothing should produce
        _validate_forge_clis(Config(developer=broken))


class TestTheDeveloperContainerBlock:
    """`[developer.container]` — where project code builds and runs.

    Corrects rather than refuses, one WARNING per correction, because
    `load_config` runs in the scheduler, the web app, the webhook receiver and
    every host-side skill CLI the proxy spawns per call. A typo on a knob must
    not stop any of them from starting.
    """

    def _parse(self, raw):
        from istota.config import _parse_container_block

        return _parse_container_block(raw)

    def test_the_default_is_the_behaviour_every_deployment_already_had(self):
        """No devbox, no container: development work runs on the host."""
        from istota.config import Config, container_backend

        assert container_backend(Config()) == "none"

    def test_the_retired_backend_key_is_not_a_field(self):
        from istota.config import ContainerConfig

        assert not hasattr(ContainerConfig(), "backend")

    def test_the_retired_key_is_ignored_and_says_so(self, caplog):
        """Silence would be the worst option available.

        An operator who wrote `backend = "none"` to keep builds on the host had
        that honoured until this release; on the next deploy their devbox
        starts taking the work. Dropping the key without a word is how that
        becomes a surprise at 2am rather than a line in the boot log.
        """
        with caplog.at_level(logging.WARNING):
            parsed = self._parse({"backend": "none"})

        assert "backend" not in parsed
        assert "retired" in caplog.text
        assert "[devbox] enabled" in caplog.text

    def test_a_relative_socket_dir_is_refused(self, caplog):
        """It would anchor on whatever directory the daemon was started in,
        which is not a boundary anyone chose."""
        with caplog.at_level(logging.WARNING):
            parsed = self._parse({"exec_socket_dir": "run/exec"})

        assert "exec_socket_dir" not in parsed
        assert "absolute" in caplog.text

    def test_a_bare_string_shim_list_is_refused(self, caplog):
        """`shim_commands = "npm"` iterates as *characters*, so it would install
        a shim called `n` and one called `p` — the same failure
        `sandbox_ro_paths` had, and it gets the same explicit refusal."""
        with caplog.at_level(logging.WARNING):
            parsed = self._parse({"shim_commands": "npm"})

        assert "shim_commands" not in parsed

    @pytest.mark.parametrize("entry", ["../evil", "/bin/sh", "a b", "", ".hidden"])
    def test_a_shim_entry_that_is_not_a_command_name_is_dropped(self, entry):
        """The name becomes a filename in a directory on the model's PATH, so a
        `/` would write outside it."""
        parsed = self._parse({"shim_commands": ["npm", entry]})

        assert parsed["shim_commands"] == ["npm"]

    @pytest.mark.parametrize(
        "interpreter",
        ["python", "python3", "python3.12", "sh", "bash", "env",
         "git", "gh", "glab", "tea", "istota-skill"],
    )
    def test_the_sandboxs_own_machinery_cannot_be_shimmed(self, interpreter, caplog):
        """Each of these is machinery the sandbox itself runs, so shimming one
        breaks tasks that never touch a build. The network bridge is
        `/bin/sh -c "python3 {bridge_path} … & exec env … \"$@\""` inside the
        namespace with the model's PATH in force; git's credential helper is
        registered per task and exists only on the host; `gh` and `glab` on PATH
        are the policy wrapper; `istota-skill` is the skill proxy's client.

        `python3.12` is in the list because a versioned name would otherwise
        walk past a literal refusal and it is the same binary."""
        with caplog.at_level(logging.WARNING):
            parsed = self._parse({"shim_commands": ["npm", interpreter]})

        assert parsed["shim_commands"] == ["npm"]
        assert interpreter in caplog.text

    def test_make_is_merely_absent_and_an_operator_may_add_it(self):
        """The routing argument against it is real — shimming a driver inverts
        routing for everything beneath it — but it is a judgement about
        Makefiles rather than a mechanism, so the key stays open."""
        from istota.config import DEFAULT_SHIM_COMMANDS

        assert "make" not in DEFAULT_SHIM_COMMANDS
        assert self._parse({"shim_commands": ["make"]})["shim_commands"] == ["make"]

    def test_duplicates_collapse(self):
        assert self._parse({"shim_commands": ["npm", "npm"]})["shim_commands"] == ["npm"]

    @pytest.mark.parametrize(
        "value", [float("nan"), float("inf"), "5", True, None]
    )
    def test_a_bad_timeout_takes_the_default(self, value):
        """`int(float("inf"))` raises OverflowError and `int(float("nan"))`
        raises ValueError, and TOML spells both."""
        assert "connect_timeout_seconds" not in self._parse(
            {"connect_timeout_seconds": value}
        )

    def test_timeouts_are_floored_rather_than_refused(self):
        parsed = self._parse(
            {"connect_timeout_seconds": 0, "idle_timeout_seconds": -1}
        )

        assert parsed["connect_timeout_seconds"] > 0
        assert parsed["idle_timeout_seconds"] >= 1

    def test_a_non_table_is_ignored(self):
        assert self._parse("devbox") == {}

    def test_the_block_loads_from_toml(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(
            "[developer]\n"
            'enabled = true\n'
            'repos_dir = "/srv/repos"\n\n'
            "[developer.container]\n"
            'shim_commands = ["npm", "cargo"]\n\n'
            "[devbox]\n"
            "enabled = true\n"
        )

        config = load_config(path)

        assert config.developer.container.shim_commands == ["npm", "cargo"]
        assert devbox_container_backend(config) is True

    def test_an_absent_block_is_the_default(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text('[developer]\nenabled = true\nrepos_dir = "/srv/repos"\n')

        config = load_config(path)

        assert devbox_container_backend(config) is False


class TestWebAuthMethods:
    @pytest.mark.parametrize("raw, expected", [
        ("email", ["email"]),
        (" NextCloud, EMAIL,nextcloud ", ["nextcloud", "email"]),
        ([" EMAIL ", "nextcloud", "email"], ["email", "nextcloud"]),
        ("nextcloud,none", ["none"]),
        (["email", "none", "nextcloud"], ["none"]),
        ("unknown,email", ["email"]),
        ("", ["nextcloud"]),
        ([], ["nextcloud"]),
        (["unknown"], ["nextcloud"]),
    ])
    def test_constructor_and_toml(self, raw, expected, tmp_path, monkeypatch, caplog):
        import json
        from istota.config import WebConfig

        monkeypatch.delenv("ISTOTA_WEB_AUTH", raising=False)
        cfg = Config(web=WebConfig(auth=raw))
        assert cfg.web.auth == expected
        assert cfg.web.has_method("email") == ("email" in expected)
        path = tmp_path / "config.toml"
        path.write_text("[web]\nauth = " + json.dumps(raw) + "\n")
        assert load_config(path).web.auth == expected
        if "unknown" in str(raw):
            assert "unknown method" in caplog.text
        if "none" in str(raw) and ("email" in str(raw) or "nextcloud" in str(raw)):
            assert "exclusive" in caplog.text

    @pytest.mark.parametrize("raw, expected", [
        ("email", ["email"]),
        ("NEXTCLOUD, email,nextcloud", ["nextcloud", "email"]),
        ("nextcloud,none", ["none"]),
        ("none,email", ["none"]),
        ("unknown,email", ["email"]),
        ("", ["email"]),
        ("unknown", ["email"]),
    ])
    def test_environment_override(self, raw, expected, tmp_path, monkeypatch):
        path = tmp_path / "config.toml"
        path.write_text('[web]\nauth = ["email"]\n')
        monkeypatch.setenv("ISTOTA_WEB_AUTH", raw)
        assert load_config(path).web.auth == expected

    def test_policy_settings_load(self, tmp_path):
        values = {
            "auth_enrol_ttl_hours": 24, "auth_reset_ttl_hours": 2,
            "auth_sign_in_code_ttl_minutes": 5, "auth_min_password_length": 16,
            "auth_new_browser_code": True,
            "auth_throttle_window_seconds": 600, "auth_throttle_max_email": 5,
            "auth_throttle_max_ip": 20, "auth_mail_link_max_email": 2,
            "trusted_proxy_hops": 1,
        }
        path = tmp_path / "config.toml"
        path.write_text("[web]\n" + "\n".join(f"{key} = {str(value).lower()}" for key, value in values.items()))
        cfg = load_config(path)
        for key, value in values.items():
            assert getattr(cfg.web, key) == value

    @pytest.mark.parametrize("body,expected", [
        ("auth_login_link_ttl_minutes = 7", 7),
        ("auth_login_link_ttl_minutes = 7\nauth_sign_in_code_ttl_minutes = 4", 4),
    ])
    def test_retired_login_link_ttl_carries_over(self, tmp_path, caplog, body, expected):
        """Sign-in links became codes (ISSUE-574); a tuned lifetime is not silently dropped."""
        path = tmp_path / "config.toml"
        path.write_text("[web]\n" + body + "\n")
        cfg = load_config(path)
        assert cfg.web.auth_sign_in_code_ttl_minutes == expected
        assert "auth_login_link_ttl_minutes is retired" in caplog.text
        assert "unknown" not in caplog.text.lower()


@pytest.mark.parametrize("value", [None, True, False])
def test_nav_badge_preference_config(tmp_path, value):
    path = tmp_path / "config.toml"
    field = "" if value is None else f"show_nav_unread_badges = {str(value).lower()}\n"
    path.write_text("[users.alice]\n" + field)
    assert load_config(path).users["alice"].show_nav_unread_badges is (value is True)


@pytest.mark.parametrize("value", [None, True, False])
def test_chat_read_on_view_config(tmp_path, value):
    path = tmp_path / "config.toml"
    field = "" if value is None else f"chat_read_on_view = {str(value).lower()}\n"
    path.write_text("[users.alice]\n" + field)
    assert load_config(path).users["alice"].chat_read_on_view is (value is not False)


def test_chat_read_on_view_db_row_wins(tmp_path):
    from istota import db, user_profiles
    from istota.lib import toml_write

    database = tmp_path / "framework.db"
    db.init_db(database)
    user_profiles.ensure_profile(database, "alice")
    path = tmp_path / "config.toml"
    path.write_text(toml_write.dumps({
        "db_path": str(database),
        "users": {"alice": {"chat_read_on_view": True}},
    }))
    user_profiles.update_profile(database, "alice", chat_read_on_view=False)
    assert load_config(path).users["alice"].chat_read_on_view is False
    user_profiles.update_profile(database, "alice", chat_read_on_view=True)
    assert load_config(path).users["alice"].chat_read_on_view is True


def test_nav_badge_preference_survives_config_reload(tmp_path):
    from istota import db, user_profiles
    from istota.lib import toml_write

    database = tmp_path / "framework.db"
    db.init_db(database)
    user_profiles.ensure_profile(database, "alice")
    path = tmp_path / "config.toml"
    path.write_text(toml_write.dumps({
        "db_path": str(database),
        "users": {"alice": {"show_nav_unread_badges": False}},
    }))
    user_profiles.update_profile(database, "alice", show_nav_unread_badges=True)
    assert load_config(path).users["alice"].show_nav_unread_badges is True
    user_profiles.update_profile(database, "alice", show_nav_unread_badges=False)
    assert load_config(path).users["alice"].show_nav_unread_badges is False
