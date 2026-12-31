"""Tests for channel sleep cycle functionality in istota.memory.sleep_cycle."""

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from istota import db
from istota.config import Config, ChannelSleepCycleConfig, MemorySearchConfig
from istota.memory.sleep_cycle import (
    _task_timestamp,
    gather_channel_data,
    build_channel_memory_extraction_prompt,
    process_channel_sleep_cycle,
    cleanup_old_channel_memory_files,
    maintain_channel_memory,
    check_channel_sleep_cycles,
    NO_NEW_MEMORIES,
    MAX_DAY_DATA_CHARS,
)


@pytest.fixture
def mount_config(tmp_path):
    mount = tmp_path / "mount"
    mount.mkdir()
    return Config(
        db_path=tmp_path / "test.db",
        temp_dir=tmp_path / "temp",
        workspace_path=mount,
        channel_sleep_cycle=ChannelSleepCycleConfig(
            enabled=True,
            cron="0 3 * * *",
            lookback_hours=24,
            memory_retention_days=90,
        ),
    )


class TestGatherChannelData:
    def test_returns_empty_when_no_tasks(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            result = gather_channel_data(mount_config, conn, "room123", 24, None)
        assert result == ""

    def test_gathers_tasks_for_channel(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Deploy the API", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="API deployed successfully.")

            result = gather_channel_data(mount_config, conn, "room123", 24, None)

        assert "Deploy the API" in result
        assert "API deployed successfully." in result
        assert "alice" in result  # user attribution

    def test_filters_by_conversation_token(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            t1 = db.create_task(
                conn, prompt="Room 123 task", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t1, "running")
            db.update_task_status(conn, t1, "completed", result="Done 1")

            t2 = db.create_task(
                conn, prompt="Room 456 task", user_id="bob",
                conversation_token="room456",
            )
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="Done 2")

            result = gather_channel_data(mount_config, conn, "room123", 24, None)

        assert "Room 123 task" in result
        assert "Room 456 task" not in result

    def test_includes_user_attribution(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Check status", user_id="bob",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="All good")

            result = gather_channel_data(mount_config, conn, "room123", 24, None)

        assert "user: bob" in result

    def test_respects_after_task_id(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            t1 = db.create_task(
                conn, prompt="First task", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t1, "running")
            db.update_task_status(conn, t1, "completed", result="Result 1")

            t2 = db.create_task(
                conn, prompt="Second task", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="Result 2")

            result = gather_channel_data(mount_config, conn, "room123", 24, t1)

        assert "First task" not in result
        assert "Second task" in result

    def test_truncates_long_data(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            for i in range(100):
                t = db.create_task(
                    conn, prompt="x" * 500, user_id="alice",
                    conversation_token="room123",
                )
                db.update_task_status(conn, t, "running")
                db.update_task_status(conn, t, "completed", result="y" * 500)

            result = gather_channel_data(mount_config, conn, "room123", 24, None)

        assert len(result) <= MAX_DAY_DATA_CHARS + 100
        assert "truncated" in result


class TestBuildChannelMemoryExtractionPrompt:
    def test_includes_channel_token(self):
        prompt = build_channel_memory_extraction_prompt("room123", "some data", None, "2026-02-07")
        assert "room123" in prompt

    def test_includes_day_data(self):
        prompt = build_channel_memory_extraction_prompt(
            "room123", "Decided to use GraphQL", None, "2026-02-07"
        )
        assert "Decided to use GraphQL" in prompt

    def test_includes_existing_memory(self):
        prompt = build_channel_memory_extraction_prompt(
            "room123", "data", "- Migrating to Python 3.12", "2026-02-07"
        )
        assert "Migrating to Python 3.12" in prompt
        assert "Do NOT repeat" in prompt

    def test_no_existing_memory_section_when_none(self):
        prompt = build_channel_memory_extraction_prompt("room123", "data", None, "2026-02-07")
        assert "Existing channel memory" not in prompt

    def test_focuses_on_shared_context(self):
        prompt = build_channel_memory_extraction_prompt("room123", "data", None, "2026-02-07")
        assert "Decisions" in prompt or "decisions" in prompt
        assert "personal" in prompt.lower() or "private" in prompt.lower()

    def test_includes_no_new_memories_sentinel(self):
        prompt = build_channel_memory_extraction_prompt("room123", "data", None, "2026-02-07")
        assert NO_NEW_MEMORIES in prompt


class TestProcessChannelSleepCycle:
    def test_skips_when_no_interactions(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            result = process_channel_sleep_cycle(mount_config, conn, "room123")
        assert result is False

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_writes_memory_file(self, mock_run, mount_config, db_path):
        mock_run.return_value = (True, "- Decided to use GraphQL (alice, 2026-02-07)\n")

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Should we use GraphQL?", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Yes, GraphQL is the way to go.")

            result = process_channel_sleep_cycle(mount_config, conn, "room123")

        assert result is True

        # The filename is TestChannelSleepCycleDating's business; this test
        # only cares that the write happened.
        memories_dir = mount_config.workspace_path / "Channels" / "room123" / "memories"
        written = list(memories_dir.glob("*.md"))
        assert len(written) == 1
        assert "GraphQL" in written[0].read_text()

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_no_file_when_no_new_memories(self, mock_run, mount_config, db_path):
        mock_run.return_value = (True, NO_NEW_MEMORIES)

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Hello", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Hi!")

            result = process_channel_sleep_cycle(mount_config, conn, "room123")

        assert result is False

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_updates_state(self, mock_run, mount_config, db_path):
        mock_run.return_value = (True, "- New channel memory (2026-02-07)\n")

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Test", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            process_channel_sleep_cycle(mount_config, conn, "room123")

            last_run, last_task = db.get_channel_sleep_cycle_last_run(conn, "room123")
            assert last_run is not None
            assert last_task == t

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_indexes_into_memory_search(self, mock_run, mount_config, db_path):
        mount_config.memory_search = MemorySearchConfig(
            enabled=True,
            auto_index_memory_files=True,
        )
        mock_run.return_value = (True, "- Channel decision (2026-02-07)\n")

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Test", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            with patch("istota.memory.search.index_file") as mock_index:
                process_channel_sleep_cycle(mount_config, conn, "room123")

                # Should have been called with channel user_id
                assert mock_index.called
                call_args = mock_index.call_args
                assert call_args[0][1] == "channel:room123"
                assert call_args[0][4] == "channel_memory"
                assert call_args[1]["created_at"] == Path(call_args[0][2]).stem

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_leaves_durable_channel_md_to_the_daily_pass(self, mock_run, mount_config, db_path):
        """CHANNEL.md is re-indexed by `maintain_channel_memory` (ISSUE-1095),
        not by the extraction, which a quiet room never reaches."""
        mount_config.memory_search = MemorySearchConfig(
            enabled=True,
            auto_index_memory_files=True,
        )
        # Seed a CHANNEL.md so the durable indexer has something to write.
        channel_dir = mount_config.workspace_path / "Channels" / "room123"
        channel_dir.mkdir(parents=True, exist_ok=True)
        (channel_dir / "CHANNEL.md").write_text("# Project status\n- using GraphQL\n")

        mock_run.return_value = (True, "- Channel decision (2026-02-07)\n")

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Test", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            with patch("istota.memory.search.index_file") as mock_index:
                process_channel_sleep_cycle(mount_config, conn, "room123")

            source_types = [c[0][4] for c in mock_index.call_args_list]
            assert "channel_memory" in source_types
            assert "channel_memory_durable" not in source_types

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_handles_timeout(self, mock_run, mount_config, db_path):
        # Brain helper returns (False, "") for any failure incl. timeout.
        mock_run.return_value = (False, "")

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Test", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            result = process_channel_sleep_cycle(mount_config, conn, "room123")

        assert result is False

    def test_no_mount_warning(self, db_path):
        """Without mount, warns, updates state, and returns False."""
        config = Config(
            db_path=db_path,
            channel_sleep_cycle=ChannelSleepCycleConfig(enabled=True),
        )

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Test", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            with patch("istota.memory.sleep_cycle._run_sleep_cycle_brain") as mock_run:
                mock_run.return_value = (True, "- Memory (2026-02-07)\n")
                result = process_channel_sleep_cycle(config, conn, "room123")

            # State must be updated even without mount, to avoid infinite reprocessing
            last_run, last_task = db.get_channel_sleep_cycle_last_run(conn, "room123")
            assert last_run is not None
            assert last_task == t

        assert result is False


class TestCleanupOldChannelMemoryFiles:
    def test_deletes_old_files(self, mount_config):
        memories_dir = mount_config.workspace_path / "Channels" / "room123" / "memories"
        memories_dir.mkdir(parents=True)

        old_date = (datetime.now() - timedelta(days=100)).strftime("%Y-%m-%d")
        (memories_dir / f"{old_date}.md").write_text("old memory")

        recent_date = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
        (memories_dir / f"{recent_date}.md").write_text("recent memory")

        deleted = cleanup_old_channel_memory_files(mount_config, "room123", 90)

        assert deleted == 1
        assert not (memories_dir / f"{old_date}.md").exists()
        assert (memories_dir / f"{recent_date}.md").exists()

    def test_keeps_recent_files(self, mount_config):
        memories_dir = mount_config.workspace_path / "Channels" / "room123" / "memories"
        memories_dir.mkdir(parents=True)

        recent_date = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
        (memories_dir / f"{recent_date}.md").write_text("recent memory")

        deleted = cleanup_old_channel_memory_files(mount_config, "room123", 90)

        assert deleted == 0

    def test_returns_zero_when_missing_dir(self, mount_config):
        deleted = cleanup_old_channel_memory_files(mount_config, "room123", 90)
        assert deleted == 0

    def test_skips_cleanup_when_retention_zero(self, mount_config):
        memories_dir = mount_config.workspace_path / "Channels" / "room123" / "memories"
        memories_dir.mkdir(parents=True)

        old_date = (datetime.now() - timedelta(days=200)).strftime("%Y-%m-%d")
        (memories_dir / f"{old_date}.md").write_text("old memory")

        deleted = cleanup_old_channel_memory_files(mount_config, "room123", 0)

        assert deleted == 0
        assert (memories_dir / f"{old_date}.md").exists()


class TestChannelSleepCycleChunkCleanup:
    """Item 4: the daily retention pass prunes old ephemeral channel chunks
    (ISSUE-1079 moved it out of the extraction)."""

    @patch("istota.memory.search.cleanup_old_chunks")
    def test_chunk_cleanup_called_when_retention_set(
        self, mock_cleanup, mount_config, db_path
    ):
        mount_config.channel_sleep_cycle.memory_retention_days = 90
        mock_cleanup.return_value = 0
        with db.get_db(db_path) as conn:
            maintain_channel_memory(mount_config, conn, "room123")
        assert mock_cleanup.called
        args = mock_cleanup.call_args.args
        kwargs = mock_cleanup.call_args.kwargs
        assert args[1] == "channel:room123"
        assert args[2] == 90
        # The default ephemeral types: the room's copies of indexed turns age
        # out with its dated files (ISSUE-1093).
        st = kwargs.get("source_types") or (args[3] if len(args) > 3 else None)
        assert st is None

    @patch("istota.memory.search.cleanup_old_chunks")
    def test_chunk_cleanup_skipped_when_retention_zero(
        self, mock_cleanup, mount_config, db_path
    ):
        mount_config.channel_sleep_cycle.memory_retention_days = 0
        with db.get_db(db_path) as conn:
            maintain_channel_memory(mount_config, conn, "room123")
        mock_cleanup.assert_not_called()


class TestCheckChannelSleepCycles:
    def test_returns_empty_when_disabled(self, mount_config, db_path):
        mount_config.channel_sleep_cycle.enabled = False
        with db.get_db(db_path) as conn:
            result = check_channel_sleep_cycles(conn, mount_config)
        assert result == []

    def test_auto_discovers_active_channels(self, mount_config, db_path):
        """Active channels are discovered from completed tasks."""
        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Test", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            # Use always-due cron so it runs
            mount_config.channel_sleep_cycle.cron = "* * * * *"

            with patch("istota.memory.sleep_cycle.process_channel_sleep_cycle") as mock_process:
                mock_process.return_value = True
                result = check_channel_sleep_cycles(conn, mount_config)

        assert "room123" in result
        mock_process.assert_called_once()

    def test_skips_when_not_due(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Test", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            # Set last run to now
            db.set_channel_sleep_cycle_last_run(conn, "room123", t)

            # Use a specific hour cron
            mount_config.channel_sleep_cycle.cron = "0 3 * * *"

            with patch("istota.memory.sleep_cycle.process_channel_sleep_cycle"):
                check_channel_sleep_cycles(conn, mount_config)

            # Whether it ran depends on current time, but no error raised

    @patch("istota.memory.sleep_cycle.process_channel_sleep_cycle")
    def test_handles_process_error_gracefully(self, mock_process, mount_config, db_path):
        mock_process.side_effect = Exception("Something went wrong")

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Test", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            mount_config.channel_sleep_cycle.cron = "* * * * *"

            # Should not raise
            result = check_channel_sleep_cycles(conn, mount_config)

        assert result == []

    def test_first_run_discovery(self, mount_config, db_path):
        """On first run, discovers channels and processes if past cron time."""
        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Test", user_id="alice",
                conversation_token="room789",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            mount_config.channel_sleep_cycle.cron = "* * * * *"  # always due

            with patch("istota.memory.sleep_cycle.process_channel_sleep_cycle") as mock_process:
                mock_process.return_value = True
                result = check_channel_sleep_cycles(conn, mount_config)

        assert "room789" in result

    def test_a_midnight_cron_starts_on_a_room_that_never_ran(self, mount_config, db_path):
        """Midnight itself counts: counted from after it, the first run never came."""
        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Test", user_id="alice", conversation_token="room790",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")
            mount_config.channel_sleep_cycle.cron = "0 0 * * *"
            with patch("istota.memory.sleep_cycle.process_channel_sleep_cycle", return_value=True):
                result = check_channel_sleep_cycles(conn, mount_config)

        assert result == ["room790"]


class TestChannelSleepCycleDating:
    """The window date, not the run date (ISSUE-470)."""

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_memory_file_is_named_for_the_window_not_the_run(
        self, mock_run, mount_config, db_path
    ):
        # A 48h lookback puts the midpoint a full day back whatever the clock
        # says, so the assertion never depends on when the test runs.
        mock_run.return_value = (True, "- Decided to use GraphQL (alice, 2026-02-07)\n")
        mount_config.channel_sleep_cycle.lookback_hours = 48

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Should we use GraphQL?", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Yes.")

            assert process_channel_sleep_cycle(mount_config, conn, "room123") is True

        expected = (
            datetime.now(ZoneInfo("UTC")) - timedelta(hours=24)
        ).strftime("%Y-%m-%d")
        memories_dir = mount_config.workspace_path / "Channels" / "room123" / "memories"
        assert (memories_dir / f"{expected}.md").exists()

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_prompt_date_matches_the_window(self, mock_run, mount_config, db_path):
        mock_run.return_value = (True, "- Something (alice, 2026-02-07)\n")
        mount_config.channel_sleep_cycle.lookback_hours = 48

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Anything?", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Sure.")

            process_channel_sleep_cycle(mount_config, conn, "room123")

        expected = (
            datetime.now(ZoneInfo("UTC")) - timedelta(hours=24)
        ).strftime("%Y-%m-%d")
        prompt = mock_run.call_args[0][1]
        assert f"Date: {expected}" in prompt

    def test_task_timestamps_are_labelled_utc(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Anything?", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Sure.")
            created_at = db.get_task(conn, t).created_at

            result = gather_channel_data(mount_config, conn, "room123", 24, None)

        stamp = _task_timestamp(created_at, ZoneInfo("UTC"))
        assert stamp.endswith("UTC")
        assert f"--- Task {t} (user: alice, cli, {stamp}) ---" in result

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_second_run_keeps_the_first_runs_bullets(
        self, mock_run, mount_config, db_path
    ):
        mount_config.channel_sleep_cycle.lookback_hours = 48

        with db.get_db(db_path) as conn:
            t1 = db.create_task(
                conn, prompt="First", user_id="alice", conversation_token="room123",
            )
            db.update_task_status(conn, t1, "running")
            db.update_task_status(conn, t1, "completed", result="One.")

            mock_run.return_value = (True, "- The first decision (alice, ref:1)\n")
            assert process_channel_sleep_cycle(mount_config, conn, "room123") is True

            t2 = db.create_task(
                conn, prompt="Second", user_id="alice", conversation_token="room123",
            )
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="Two.")

            mock_run.return_value = (True, "- The second decision (alice, ref:2)\n")
            assert process_channel_sleep_cycle(mount_config, conn, "room123") is True

        memories_dir = mount_config.workspace_path / "Channels" / "room123" / "memories"
        written = list(memories_dir.glob("*.md"))
        assert len(written) == 1, "both runs share one window date"
        text = written[0].read_text()
        assert "The first decision" in text
        assert "The second decision" in text


class TestChannelMemoryWritesRefuseLinks:
    """Local-workspace spec, stage 3: any task in the room can plant a link in
    `Channels/<token>`, so the nightly writer must not follow one."""

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_symlinked_channel_md_is_not_indexed(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        """#1061: the durable reindex read CHANNEL.md by name, so a link a
        task in the room planted put any file the daemon can read into the
        room's search index."""
        mount_config.memory_search = MemorySearchConfig(enabled=True, auto_index_memory_files=True)
        mock_run.return_value = (True, "- Decided to use GraphQL (alice, 2026-02-07)\n")
        secret = mount_config.workspace_path / "Users" / "bob" / "istota" / "config" / "USER.md"
        secret.parent.mkdir(parents=True)
        secret.write_text("bob's private notes\n")
        room = mount_config.workspace_path / "Channels" / "room123"
        room.mkdir(parents=True)
        (room / "CHANNEL.md").symlink_to(secret)

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Should we use GraphQL?", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Yes.")
            with patch("istota.memory.search.index_file", return_value=1) as mock_index:
                maintain_channel_memory(mount_config, conn, "room123")

        indexed = [c[0][3] for c in mock_index.call_args_list]
        assert not any("bob's private notes" in text for text in indexed)
        assert "channel_memory_durable" not in [c[0][4] for c in mock_index.call_args_list]

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_text_indexed_through_a_link_before_the_fix_is_removed(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        """#1061: chunks indexed through a planted link are keyed by the link's
        target and outside retention, so refusing the next read is not enough:
        the daily pass drops every durable source but the room's own."""
        from istota.memory.search import index_file

        mount_config.memory_search = MemorySearchConfig(enabled=True, auto_index_memory_files=True)
        mock_run.return_value = (True, "- Decided to use GraphQL (alice, 2026-02-07)\n")
        secret = mount_config.workspace_path / "Users" / "bob" / "istota" / "config" / "USER.md"
        secret.parent.mkdir(parents=True)
        secret.write_text("bob's private notes\n")
        room = mount_config.workspace_path / "Channels" / "room123"
        room.mkdir(parents=True)
        (room / "CHANNEL.md").symlink_to(secret)
        durable = (
            "SELECT source_id, content FROM memory_chunks WHERE user_id = 'channel:room123' "
            "AND source_type = 'channel_memory_durable'"
        )

        with db.get_db(db_path) as conn:
            # What the old reader left behind.
            index_file(conn, "channel:room123", str(room / "CHANNEL.md"),
                       "bob's private notes", "channel_memory_durable")
            t = db.create_task(
                conn, prompt="Should we use GraphQL?", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Yes.")
            maintain_channel_memory(mount_config, conn, "room123")
            after_refusal = conn.execute(durable).fetchall()

            # A real CHANNEL.md replaces it; only that file's chunks remain.
            (room / "CHANNEL.md").unlink()
            (room / "CHANNEL.md").write_text("# Project status\n- using GraphQL\n")
            t2 = db.create_task(
                conn, prompt="And REST?", user_id="alice", conversation_token="room123",
            )
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="No.")
            maintain_channel_memory(mount_config, conn, "room123")
            after_real_file = conn.execute(durable).fetchall()

        assert after_refusal == []
        assert after_real_file and all("bob" not in r[1] for r in after_real_file)
        assert {r[0] for r in after_real_file} == {str((room / "CHANNEL.md").resolve())}

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_symlinked_memories_dir_gets_no_write(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        mock_run.return_value = (True, "- Decided to use GraphQL (alice, 2026-02-07)\n")
        outside = tmp_path / "outside"
        outside.mkdir()
        room = mount_config.workspace_path / "Channels" / "room123"
        room.mkdir(parents=True)
        (room / "memories").symlink_to(outside, target_is_directory=True)

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Should we use GraphQL?", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Yes.")
            result = process_channel_sleep_cycle(mount_config, conn, "room123")

        assert result is False
        assert list(outside.iterdir()) == []

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_symlinked_room_dir_gets_no_write(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        mock_run.return_value = (True, "- Decided to use GraphQL (alice, 2026-02-07)\n")
        outside = tmp_path / "outside"
        outside.mkdir()
        channels = mount_config.workspace_path / "Channels"
        channels.mkdir()
        (channels / "room123").symlink_to(outside, target_is_directory=True)

        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Should we use GraphQL?", user_id="alice",
                conversation_token="room123",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Yes.")
            result = process_channel_sleep_cycle(mount_config, conn, "room123")

        assert result is False
        assert list(outside.iterdir()) == []


def _backdate(conn, user_id, source_type, source_id, days):
    when = (datetime.now(ZoneInfo("UTC")) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE memory_chunks SET created_at = ? "
        "WHERE user_id = ? AND source_type = ? AND source_id = ?",
        (when, user_id, source_type, source_id),
    )
    conn.commit()


def _chunk_keys(conn, user_id):
    return {
        (r[0], r[1]) for r in conn.execute(
            "SELECT source_type, source_id FROM memory_chunks WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    }


class TestChannelRetentionCoversRoomTurnCopies:
    """ISSUE-1093: the scheduler indexes each room turn under the user and under
    `channel:<token>`. The user's copy aged out with `memory_retention_days`;
    the room's copy never did, and kept matching search in that room."""

    @patch("istota.memory.search.enable_vec_extension", return_value=False)
    @patch("istota.memory.search.ensure_vec_table", return_value=False)
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_an_old_room_copy_of_a_turn_is_pruned(
        self, mock_run, _vec_table, _vec_ext, mount_config, db_path
    ):
        from istota.memory.search import _insert_chunks, index_conversation, search

        # Search off so the night does not re-index CHANNEL.md: the durable row
        # below is here to prove retention leaves it alone, not the re-index.
        mount_config.memory_search = MemorySearchConfig(enabled=False)
        mount_config.channel_sleep_cycle.memory_retention_days = 30
        mock_run.return_value = (True, "- mem (alice, 2026-04-08)\n")
        room = "channel:room123"
        with db.get_db(db_path) as conn:
            index_conversation(conn, room, 9001, "my passport number is quokkafern 9", "Noted.")
            index_conversation(conn, room, 9002, "the heronlark delivery is Tuesday", "Got it.")
            _insert_chunks(
                conn, room, "channel_memory_durable", "/m/Channels/room123/CHANNEL.md",
                ["- spare key under the heronstone planter"],
            )
            _backdate(conn, room, "conversation", "9001", days=400)
            _backdate(conn, room, "channel_memory_durable", "/m/Channels/room123/CHANNEL.md", days=400)

            t = db.create_task(conn, prompt="x", user_id="alice", conversation_token="room123")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="r")
            assert process_channel_sleep_cycle(mount_config, conn, "room123") is True
            maintain_channel_memory(mount_config, conn, "room123")

            left = _chunk_keys(conn, room)
            found = search(conn, room, "quokkafern", vector=False)

        assert ("conversation", "9001") not in left
        assert found == []
        assert ("conversation", "9002") in left
        assert ("channel_memory_durable", "/m/Channels/room123/CHANNEL.md") in left


    @patch("istota.memory.search.enable_vec_extension", return_value=False)
    @patch("istota.memory.search.ensure_vec_table", return_value=False)
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_copy_under_the_rooms_alias_is_pruned(
        self, mock_run, _vec_table, _vec_ext, mount_config, db_path
    ):
        """Recall reads every alias of a room, such as a phone room's pre-room
        hash token, so retention has to reach them too."""
        from istota.memory.search import index_conversation

        mount_config.memory_search = MemorySearchConfig(enabled=False)
        mount_config.channel_sleep_cycle.memory_retention_days = 30
        mock_run.return_value = (True, "- mem (alice, 2026-04-08)\n")
        with db.get_db(db_path) as conn:
            db.register_room(conn, "rm_phone", "alice", origin="web")
            conn.execute(
                "INSERT INTO room_token_migration VALUES (?, ?, ?)",
                ("hash-old", "rm_phone", "2026-01-01T00:00:00Z"),
            )
            index_conversation(conn, "channel:hash-old", 9101, "the locker code is fenwhistle", "Noted.")
            _backdate(conn, "channel:hash-old", "conversation", "9101", days=400)

            t = db.create_task(conn, prompt="x", user_id="alice", conversation_token="rm_phone")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="r")
            assert process_channel_sleep_cycle(mount_config, conn, "rm_phone") is True
            maintain_channel_memory(mount_config, conn, "rm_phone")

            assert _chunk_keys(conn, "channel:hash-old") == set()


class TestReindexChannelDurableClearsAVanishedFile:
    """ISSUE-1094: a deleted or emptied CHANNEL.md stayed in the index, since
    the channel cycle's re-index returned early on a missing or blank file."""

    @pytest.fixture(autouse=True)
    def _no_vec(self):
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            yield

    @staticmethod
    def _channel_md(config, token="room123"):
        d = config.workspace_path / "Channels" / token
        d.mkdir(parents=True, exist_ok=True)
        return d / "CHANNEL.md"

    @staticmethod
    def _durable(conn, token="room123"):
        return conn.execute(
            "SELECT content FROM memory_chunks "
            "WHERE user_id = ? AND source_type = 'channel_memory_durable'",
            (f"channel:{token}",),
        ).fetchall()

    def test_a_deleted_channel_md_leaves_the_index(self, mount_config, db_path):
        from istota.memory.sleep_cycle import _reindex_channel_durable

        md = self._channel_md(mount_config)
        md.write_text("- spare key under the heronstone planter\n")
        with db.get_db(db_path) as conn:
            _reindex_channel_durable(mount_config, conn, "room123")
            assert len(self._durable(conn)) == 1
            md.unlink()
            _reindex_channel_durable(mount_config, conn, "room123")
            assert self._durable(conn) == []

    def test_an_emptied_channel_md_leaves_the_index(self, mount_config, db_path):
        from istota.memory.sleep_cycle import _reindex_channel_durable

        md = self._channel_md(mount_config)
        md.write_text("- spare key under the heronstone planter\n")
        with db.get_db(db_path) as conn:
            _reindex_channel_durable(mount_config, conn, "room123")
            md.write_text("  \n")
            _reindex_channel_durable(mount_config, conn, "room123")
            assert self._durable(conn) == []

    def test_another_rooms_rows_stay(self, mount_config, db_path):
        from istota.memory.sleep_cycle import _reindex_channel_durable

        mine = self._channel_md(mount_config, "room123")
        theirs = self._channel_md(mount_config, "room456")
        mine.write_text("- spare key under the heronstone planter\n")
        theirs.write_text("- the gate code is lanternmoss\n")
        with db.get_db(db_path) as conn:
            _reindex_channel_durable(mount_config, conn, "room123")
            _reindex_channel_durable(mount_config, conn, "room456")
            mine.unlink()
            _reindex_channel_durable(mount_config, conn, "room123")
            assert self._durable(conn, "room123") == []
            assert len(self._durable(conn, "room456")) == 1

    def test_a_refused_read_keeps_the_rows(self, mount_config, db_path, tmp_path, caplog):
        """A link is not an absence: the rows stay, and the refusal is logged."""
        from istota.memory.sleep_cycle import _reindex_channel_durable

        md = self._channel_md(mount_config)
        md.write_text("- spare key under the heronstone planter\n")
        elsewhere = tmp_path / "elsewhere.md"
        elsewhere.write_text("- somebody else's notes\n")
        with db.get_db(db_path) as conn:
            _reindex_channel_durable(mount_config, conn, "room123")
            md.unlink()
            md.symlink_to(elsewhere)
            with caplog.at_level("WARNING", logger="istota.memory_search"):
                _reindex_channel_durable(mount_config, conn, "room123")
            rows = self._durable(conn)
        assert [r[0] for r in rows] == ["- spare key under the heronstone planter"]
        assert any("room123" in r.getMessage() for r in caplog.records)


def _room_task(conn, prompt, token="room123", user_id="alice"):
    t = db.create_task(conn, prompt=prompt, user_id=user_id, conversation_token=token)
    db.update_task_status(conn, t, "running")
    db.update_task_status(conn, t, "completed", result="Yes.")
    return t


class TestAChannelRunThatPaidForTheModelIsRecorded:
    """ISSUE-1078, the channel half: a refused write or a failed brain call
    records the run without moving the watermark, so the room waits for its
    next scheduled run instead of re-extracting every tick."""

    def _due_daily(self, mount_config, conn):
        mount_config.channel_sleep_cycle.cron = "0 0 * * *"
        conn.execute(
            "INSERT INTO channel_sleep_cycle_state (conversation_token, last_run_at) "
            "VALUES ('room123', datetime('now', '-2 days'))"
        )
        return db.get_channel_sleep_cycle_last_run(conn, "room123")[0]

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_refused_memories_dir_is_not_retried_every_tick(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        mock_run.return_value = (True, "- Decided to use GraphQL (alice, 2026-02-07)\n")
        outside = tmp_path / "outside"
        outside.mkdir()
        room = mount_config.workspace_path / "Channels" / "room123"
        room.mkdir(parents=True)
        (room / "memories").symlink_to(outside, target_is_directory=True)

        with db.get_db(db_path) as conn:
            seeded = self._due_daily(mount_config, conn)
            _room_task(conn, "Should we use GraphQL?")
            for _ in range(3):
                check_channel_sleep_cycles(conn, mount_config)
            last_run, last_task = db.get_channel_sleep_cycle_last_run(conn, "room123")

        assert mock_run.call_count == 1
        assert last_run != seeded
        assert last_task is None

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_refused_room_dir_is_not_retried_every_tick(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        mock_run.return_value = (True, "- Decided to use GraphQL (alice, 2026-02-07)\n")
        outside = tmp_path / "outside"
        outside.mkdir()
        channels = mount_config.workspace_path / "Channels"
        channels.mkdir()
        (channels / "room123").symlink_to(outside, target_is_directory=True)

        with db.get_db(db_path) as conn:
            seeded = self._due_daily(mount_config, conn)
            _room_task(conn, "Should we use GraphQL?")
            for _ in range(3):
                check_channel_sleep_cycles(conn, mount_config)
            last_run, last_task = db.get_channel_sleep_cycle_last_run(conn, "room123")

        assert mock_run.call_count == 1
        assert last_run != seeded
        assert last_task is None

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_refused_dated_file_is_not_retried_every_tick(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        from istota.memory.sleep_cycle import _window_date_str

        mock_run.return_value = (True, "- Decided to use GraphQL (alice, 2026-02-07)\n")
        memories = mount_config.workspace_path / "Channels" / "room123" / "memories"
        memories.mkdir(parents=True)
        victim = tmp_path / "victim"
        victim.write_text("keep")
        (memories / (_window_date_str(24, ZoneInfo("UTC")) + ".md")).symlink_to(victim)

        with db.get_db(db_path) as conn:
            seeded = self._due_daily(mount_config, conn)
            _room_task(conn, "Should we use GraphQL?")
            for _ in range(3):
                check_channel_sleep_cycles(conn, mount_config)
            last_run, last_task = db.get_channel_sleep_cycle_last_run(conn, "room123")

        assert mock_run.call_count == 1
        assert victim.read_text() == "keep"
        assert last_run != seeded
        assert last_task is None

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_failed_brain_call_waits_for_the_next_run(
        self, mock_run, mount_config, db_path,
    ):
        mock_run.return_value = (False, "")

        with db.get_db(db_path) as conn:
            seeded = self._due_daily(mount_config, conn)
            _room_task(conn, "Should we use GraphQL?")
            for _ in range(3):
                check_channel_sleep_cycles(conn, mount_config)
            last_run, last_task = db.get_channel_sleep_cycle_last_run(conn, "room123")

        assert mock_run.call_count == 1
        assert last_run != seeded
        assert last_task is None

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_an_open_breaker_keeps_the_retry_its_own(
        self, mock_run, mount_config, db_path,
    ):
        mock_run.return_value = (False, "")

        with db.get_db(db_path) as conn:
            _room_task(conn, "Should we use GraphQL?")
            with patch(
                "istota.memory.sleep_cycle.primary_brain_unavailable",
                return_value=(False, "unavailable"),
            ):
                assert process_channel_sleep_cycle(mount_config, conn, "room123") is False
            last_run, _ = db.get_channel_sleep_cycle_last_run(conn, "room123")

        assert last_run is None

    @patch("istota.memory.sleep_cycle.process_channel_sleep_cycle")
    def test_an_exception_waits_for_the_next_run(
        self, mock_process, mount_config, db_path,
    ):
        mock_process.side_effect = RuntimeError("boom")

        with db.get_db(db_path) as conn:
            seeded = self._due_daily(mount_config, conn)
            _room_task(conn, "Should we use GraphQL?")
            for _ in range(3):
                check_channel_sleep_cycles(conn, mount_config)
            last_run, _ = db.get_channel_sleep_cycle_last_run(conn, "room123")

        assert mock_process.call_count == 1
        assert last_run != seeded


def _set_completed_at(conn, task_id, when):
    conn.execute(
        "UPDATE tasks SET completed_at = ? WHERE id = ?",
        (when.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S"), task_id),
    )


class TestTheChannelWatermarkIsWhatWasRead:
    """ISSUE-1077, the channel half."""

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_task_finishing_during_the_brain_call_reaches_the_next_run(
        self, mock_run, mount_config, db_path,
    ):
        with db.get_db(db_path) as conn:
            _room_task(conn, "EARLY question")

            def first_night(config, prompt, **kwargs):
                _room_task(conn, "LATE question")
                return True, NO_NEW_MEMORIES

            mock_run.side_effect = first_night
            process_channel_sleep_cycle(mount_config, conn, "room123")
            first_prompt = mock_run.call_args.args[1]

            mock_run.side_effect = None
            mock_run.return_value = (True, NO_NEW_MEMORIES)
            process_channel_sleep_cycle(mount_config, conn, "room123")
            second_prompt = mock_run.call_args.args[1]

        assert "LATE question" not in first_prompt
        assert "LATE question" in second_prompt
        assert "EARLY question" not in second_prompt

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_lower_id_task_completing_later_reaches_the_next_run(
        self, mock_run, mount_config, db_path,
    ):
        mock_run.return_value = (True, NO_NEW_MEMORIES)
        now = datetime.now(ZoneInfo("UTC"))
        with db.get_db(db_path) as conn:
            slow = db.create_task(
                conn, prompt="SLOW question", user_id="alice", conversation_token="room123",
            )
            fast = _room_task(conn, "FAST question")
            _set_completed_at(conn, fast, now - timedelta(minutes=10))
            process_channel_sleep_cycle(mount_config, conn, "room123")

            db.update_task_status(conn, slow, "running")
            db.update_task_status(conn, slow, "completed", result="Approved.")
            process_channel_sleep_cycle(mount_config, conn, "room123")
            second_prompt = mock_run.call_args.args[1]

        assert "SLOW question" in second_prompt
        assert "FAST question" not in second_prompt

    def test_a_room_active_only_on_the_window_s_first_day_is_found(
        self, mount_config, db_path,
    ):
        """Discovery compared an ISO 'T' bound with SQLite's ' ' form, so a
        room whose traffic was all on the window's first UTC day was missed."""
        mount_config.channel_sleep_cycle.cron = "0 0 * * *"
        with db.get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO channel_sleep_cycle_state (conversation_token, last_run_at) "
                "VALUES ('room123', datetime('now', '-2 days'))"
            )
            t = _room_task(conn, "FIRST DAY question")
            _set_completed_at(
                conn, t,
                datetime.now(ZoneInfo("UTC")) - timedelta(hours=24) + timedelta(seconds=30),
            )
            with patch(
                "istota.memory.sleep_cycle.process_channel_sleep_cycle", return_value=False,
            ) as mock_process:
                check_channel_sleep_cycles(conn, mount_config)

        assert [c.args[2] for c in mock_process.call_args_list] == ["room123"]

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_watermark_from_before_the_cursor_still_holds(
        self, mock_run, mount_config, db_path,
    ):
        mock_run.return_value = (True, NO_NEW_MEMORIES)
        with db.get_db(db_path) as conn:
            old = _room_task(conn, "OLD question")
            db.set_channel_sleep_cycle_last_run(conn, "room123", old)
            new = _room_task(conn, "NEW question")
            process_channel_sleep_cycle(mount_config, conn, "room123")
            prompt = mock_run.call_args.args[1]
            completed_at, task_id = db.get_channel_sleep_cycle_cursor(conn, "room123")

        assert "NEW question" in prompt
        assert "OLD question" not in prompt
        assert task_id == new
        assert completed_at is not None
