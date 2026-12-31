"""Configuration loading for istota.sleep_cycle module."""

import json
import logging
import os
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from istota import db
from istota.config import Config, SleepCycleConfig, UserConfig
from istota.memory import sleep_cycle as sleep_cycle_module
from istota.memory.sleep_cycle import (
    _append_dated_memory,
    _excerpt,
    _task_timestamp,
    _window_date_str,
    _parse_structured_extraction,
    _topics_per_chunk,
    _windows_per_chunk,
    gather_day_data,
    build_memory_extraction_prompt,
    process_user_sleep_cycle,
    cleanup_old_memory_files,
    check_sleep_cycles,
    curate_user_memory,
    maintain_user_memory,
    NO_NEW_MEMORIES,
    MAX_DAY_DATA_CHARS,
    SUGGESTED_PREDICATES,
)


@pytest.fixture
def mount_config(tmp_path):
    mount = tmp_path / "mount"
    mount.mkdir()
    # The curation audit trail and the USER.md fingerprint are rows in the
    # framework KV store, so curation tests need a real database behind
    # `db_path` rather than just a path.
    from istota import db as _db
    _db.init_db(tmp_path / "test.db")
    return Config(
        db_path=tmp_path / "test.db",
        temp_dir=tmp_path / "temp",
        workspace_path=mount,
        sleep_cycle=SleepCycleConfig(
            enabled=True,
            cron="0 2 * * *",
            memory_retention_days=90,
            lookback_hours=24,
        ),
    )


class TestExcerpt:
    def test_short_text_unchanged(self):
        assert _excerpt("hello world", 100) == "hello world"

    def test_empty_string_unchanged(self):
        assert _excerpt("", 100) == ""

    def test_none_returns_empty(self):
        assert _excerpt(None, 100) == ""

    def test_long_text_returns_head_and_tail(self):
        text = "A" * 200 + "MIDDLE" + "Z" * 200
        result = _excerpt(text, 100)
        assert result.startswith("A")
        assert result.endswith("Z" * 10)  # tail preserved
        assert "truncated" in result.lower() or "trimmed" in result.lower()

    def test_within_budget(self):
        text = "x" * 10000
        result = _excerpt(text, 500)
        assert len(result) <= 520  # small margin for marker

    def test_tail_content_preserved(self):
        text = "x" * 5000 + "FINAL_CONCLUSION"
        result = _excerpt(text, 500)
        assert "FINAL_CONCLUSION" in result


class TestGatherDayData:
    def test_returns_empty_when_no_tasks(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            result = gather_day_data(mount_config, conn, "alice", 24, None)
        assert result == ""

    def test_gathers_completed_tasks(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            task_id = db.create_task(conn, prompt="What's the weather?", user_id="alice")
            db.update_task_status(conn, task_id, "running")
            db.update_task_status(conn, task_id, "completed", result="It's sunny today.")

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert "What's the weather?" in result
        assert "It's sunny today." in result
        assert f"Task {task_id}" in result

    def test_respects_after_task_id(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            t1 = db.create_task(conn, prompt="First", user_id="alice")
            db.update_task_status(conn, t1, "running")
            db.update_task_status(conn, t1, "completed", result="Result 1")

            t2 = db.create_task(conn, prompt="Second", user_id="alice")
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="Result 2")

            result = gather_day_data(mount_config, conn, "alice", 24, t1)

        assert "First" not in result
        assert "Second" in result

    def test_only_includes_target_user(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            t1 = db.create_task(conn, prompt="Alice task", user_id="alice")
            db.update_task_status(conn, t1, "running")
            db.update_task_status(conn, t1, "completed", result="Alice result")

            t2 = db.create_task(conn, prompt="Bob task", user_id="bob")
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="Bob result")

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert "Alice task" in result
        assert "Bob task" not in result

    def test_truncates_long_data(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            # Create enough tasks to exceed MAX_DAY_DATA_CHARS
            for i in range(100):
                t = db.create_task(conn, prompt="x" * 500, user_id="alice")
                db.update_task_status(conn, t, "running")
                db.update_task_status(conn, t, "completed", result="y" * 500)

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert len(result) <= MAX_DAY_DATA_CHARS + 100  # some margin for truncation marker
        assert "truncated" in result

    def test_a_busy_day_keeps_every_conversation(self, mount_config, db_path):
        """The tools a task ran count in its share, and jobs only shorten jobs."""
        trace = json.dumps([
            {"type": "tool", "text": "Bash", "raw": "istota-skill search\n" * 9}
        ] * 9)
        with db.get_db(db_path) as conn:
            for i in range(300):
                source = "web" if i % 5 == 0 else "scheduled"
                t = db.create_task(
                    conn, prompt=f"{source}-{i}. " + "x" * 400, user_id="alice",
                    source_type=source,
                )
                db.update_task_status(conn, t, "running")
                db.update_task_status(
                    conn, t, "completed", result="y" * 800, execution_trace=trace)

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert len(result) <= MAX_DAY_DATA_CHARS
        assert [i for i in range(0, 300, 5) if f"web-{i}." not in result] == []
        assert result.count("Tools (9): istota-skill") >= 60
        assert "AUTOMATED/SCHEDULED OUTPUT" in result and "scheduled-299." in result

    def test_a_short_turn_leaves_its_room_to_a_long_one(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            for prompt, answer in [("Sold the kayak.", "Noted.")] * 50 + [("Report", "z" * 30000)]:
                t = db.create_task(conn, prompt=prompt, user_id="alice", source_type="web")
                db.update_task_status(conn, t, "running")
                db.update_task_status(conn, t, "completed", result=answer)

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert result.count("Sold the kayak.") == 50 and "z" * 30000 in result

    def test_small_tasks_not_truncated(self, mount_config, db_path):
        """Two small tasks should appear in full with no trimming."""
        with db.get_db(db_path) as conn:
            t1 = db.create_task(conn, prompt="Short prompt", user_id="alice")
            db.update_task_status(conn, t1, "running")
            db.update_task_status(conn, t1, "completed", result="Short result")

            t2 = db.create_task(conn, prompt="Another prompt", user_id="alice")
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="Another result")

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert "Short prompt" in result
        assert "Short result" in result
        assert "Another prompt" in result
        assert "Another result" in result
        assert "truncated" not in result

    def test_tail_preserved_in_long_results(self, mount_config, db_path):
        """A task with a long result should preserve content near the end."""
        with db.get_db(db_path) as conn:
            long_result = "x" * 10000 + "FINAL_CONCLUSION_HERE"
            t = db.create_task(conn, prompt="Analyze project", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result=long_result)

            # Add many more tasks to force per-task budget below result length
            for i in range(20):
                t2 = db.create_task(conn, prompt=f"task {i}", user_id="alice")
                db.update_task_status(conn, t2, "running")
                db.update_task_status(conn, t2, "completed", result=f"result {i}")

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert "FINAL_CONCLUSION_HERE" in result

    def test_conversation_grouping(self, mount_config, db_path):
        """Tasks sharing a conversation_token should be grouped together."""
        with db.get_db(db_path) as conn:
            for i in range(3):
                t = db.create_task(
                    conn, prompt=f"Message {i}", user_id="alice",
                    conversation_token="conv123",
                )
                db.update_task_status(conn, t, "running")
                db.update_task_status(conn, t, "completed", result=f"Reply {i}")

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert "Conversation" in result
        assert "conv123" in result
        assert "3 messages" in result

    def test_standalone_tasks_no_group_header(self, mount_config, db_path):
        """Tasks without conversation_token should not get a group header."""
        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="CLI task", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert "Conversation" not in result

    def test_separates_interactive_and_automated_sections(self, mount_config, db_path):
        """Talk and briefing tasks appear in separate labeled sections."""
        with db.get_db(db_path) as conn:
            t1 = db.create_task(
                conn, prompt="What's the weather?", user_id="alice", source_type="talk",
            )
            db.update_task_status(conn, t1, "running")
            db.update_task_status(conn, t1, "completed", result="It's sunny.")

            t2 = db.create_task(
                conn, prompt="Morning briefing", user_id="alice", source_type="briefing",
            )
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="Here's your briefing.")

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert "INTERACTIVE CONVERSATIONS" in result
        assert "AUTOMATED/SCHEDULED OUTPUT" in result
        # Interactive task in the interactive section (appears before automated header)
        interactive_pos = result.index("INTERACTIVE CONVERSATIONS")
        automated_pos = result.index("AUTOMATED/SCHEDULED OUTPUT")
        weather_pos = result.index("What's the weather?")
        briefing_pos = result.index("Morning briefing")
        assert interactive_pos < weather_pos < automated_pos < briefing_pos

    @pytest.mark.parametrize(
        "source_type", ["web", "sms", "whatsapp", "repl", "istota_file"],
    )
    def test_every_surface_a_person_types_at_is_interactive(
        self, mount_config, db_path, source_type,
    ):
        """ISSUE-1011: web chat, SMS, WhatsApp and REPL turns were filed under
        AUTOMATED with 20% of the budget and the bot-output framing."""
        with db.get_db(db_path) as conn:
            t1 = db.create_task(
                conn, prompt="I moved to Lisbon last week", user_id="alice",
                source_type=source_type,
            )
            db.update_task_status(conn, t1, "running")
            db.update_task_status(conn, t1, "completed", result="Noted.")

            t2 = db.create_task(
                conn, prompt="Morning briefing", user_id="alice", source_type="briefing",
            )
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="Here's your briefing.")

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        automated_pos = result.index("AUTOMATED/SCHEDULED OUTPUT")
        assert result.index("I moved to Lisbon") < automated_pos

    def test_the_set_covers_every_live_surface(self):
        """The executor's set names every surface with a live user behind the
        turn; this one asks a wider question (did the user write it), so it
        must hold all of those and the web admin's "a person doing something"
        set is the same answer."""
        from istota import executor
        from istota.memory import sleep_cycle
        from istota.webui import app as web_app

        assert set(executor._INTERACTIVE_SOURCE_TYPES) <= sleep_cycle.INTERACTIVE_SOURCE_TYPES
        assert sleep_cycle.INTERACTIVE_SOURCE_TYPES == web_app._INTERACTIVE_SOURCES

    def test_automated_tasks_get_reduced_budget(self, mount_config, db_path):
        """Automated section should be shorter than interactive when both exist."""
        with db.get_db(db_path) as conn:
            # One interactive task with long content
            t1 = db.create_task(
                conn, prompt="A" * 2000, user_id="alice", source_type="talk",
            )
            db.update_task_status(conn, t1, "running")
            db.update_task_status(conn, t1, "completed", result="B" * 2000)

            # One automated task with equally long content
            t2 = db.create_task(
                conn, prompt="C" * 2000, user_id="alice", source_type="cron",
            )
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="D" * 2000)

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        automated_pos = result.index("AUTOMATED/SCHEDULED OUTPUT")
        interactive_section = result[:automated_pos]
        automated_section = result[automated_pos:]
        # Interactive section should be larger (80% budget vs 20%)
        assert len(interactive_section) > len(automated_section)

    def test_only_interactive_omits_automated_header(self, mount_config, db_path):
        """When only talk tasks exist, no automated section header appears."""
        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Hello", user_id="alice", source_type="talk",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Hi there")

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert "INTERACTIVE CONVERSATIONS" in result
        assert "AUTOMATED" not in result

    def test_only_automated_omits_interactive_header(self, mount_config, db_path):
        """When only cron tasks exist, no interactive section header appears."""
        with db.get_db(db_path) as conn:
            t = db.create_task(
                conn, prompt="Check status", user_id="alice", source_type="cron",
            )
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="All good")

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        assert "INTERACTIVE" not in result
        assert "AUTOMATED/SCHEDULED OUTPUT" in result


class TestBuildMemoryExtractionPrompt:
    def test_includes_user_id(self):
        prompt = build_memory_extraction_prompt("alice", "some data", None, "2026-01-28")
        assert "alice" in prompt

    def test_includes_day_data(self):
        prompt = build_memory_extraction_prompt("alice", "User asked about weather", None, "2026-01-28")
        assert "User asked about weather" in prompt

    def test_includes_existing_memory(self):
        prompt = build_memory_extraction_prompt(
            "alice", "data", "- Prefers morning meetings", "2026-01-28"
        )
        assert "Prefers morning meetings" in prompt
        assert "Do NOT repeat" in prompt

    def test_no_existing_memory_section_when_none(self):
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "Existing long-term memory" not in prompt

    def test_includes_date(self):
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "2026-01-28" in prompt

    def test_includes_no_new_memories_sentinel(self):
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert NO_NEW_MEMORIES in prompt

    def test_prompt_includes_depth_guidance(self):
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "months" in prompt.lower()

    def test_prompt_includes_self_contained_guidance(self):
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "self-contained" in prompt.lower()

    def test_prompt_discourages_thin_bullets(self):
        """Prompt should include a good/bad example to guide extraction depth."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        # Should have a concrete example, not just "concise bullet points"
        assert "Bad:" in prompt or "Good:" in prompt

    def test_prompt_encourages_light_day_extraction(self):
        """Prompt should say it's OK to extract from days with few interactions."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "few interactions" in prompt.lower() or "single" in prompt.lower()

    def test_prompt_includes_source_type_guidance(self):
        """Prompt should explain how to treat interactive vs automated sections."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "INTERACTIVE CONVERSATIONS" in prompt
        assert "AUTOMATED/SCHEDULED OUTPUT" in prompt
        assert "Bot-generated" in prompt

    def test_prompt_includes_subject_constraints(self):
        """Prompt should constrain who facts can be about."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "Subject constraints" in prompt
        assert "alice" in prompt  # user_id should be in the constraints

    def test_prompt_includes_negative_fact_examples(self):
        """Prompt should show bad fact examples to prevent hallucinated attributions."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "Bad fact examples" in prompt
        assert "Good fact examples" in prompt

    def test_prompt_predicates_from_registry(self):
        """Every suggested predicate should appear in the prompt."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        for predicate in SUGGESTED_PREDICATES:
            assert predicate in prompt, f"Predicate '{predicate}' missing from prompt"

    def test_prompt_allows_freeform_predicates(self):
        """Prompt should indicate freeform predicates are accepted."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "Suggested predicates" in prompt
        assert "You may use other predicates" in prompt

    def test_prompt_dedup_guidance(self):
        """Prompt should instruct to put attributes in FACTS only, not MEMORIES."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "FACT only" in prompt
        assert "personal attribute" in prompt

    def test_prompt_predicate_hints(self):
        """Prompt should include usage hints for suggested predicates."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        # Check that hints are present, not just bare predicate names
        assert "single-valued" in prompt
        assert "software" in prompt  # uses_tech hint
        assert "temporary" in prompt  # staying_in/visiting hint

    def test_prompt_temporal_guidance(self):
        """Prompt should instruct to use valid_from/valid_until, not date strings in objects."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "valid_from" in prompt
        assert "valid_until" in prompt
        assert "NOT in the object string" in prompt

    def test_prompt_includes_existing_facts_when_provided(self):
        """When existing_facts is given, the prompt should include them and tell the LLM not to re-emit."""
        existing = "- carol works_at acme\n- felix allergic_to eggs"
        prompt = build_memory_extraction_prompt(
            "alice", "data", None, "2026-01-28", existing_facts=existing
        )
        assert "carol works_at acme" in prompt
        assert "felix allergic_to eggs" in prompt
        # Some form of "do not re-emit" guidance should appear near the facts section
        assert "knowledge graph" in prompt.lower()
        assert "do not repeat" in prompt.lower()
        for op in ('"op": "end"', '"op": "confirm"', '"replaces"'):
            assert op in prompt
        # A fact is ended by its id. Repeating it with an end is history.
        assert "close out" not in prompt and "closes a stale fact" not in prompt

    def test_prompt_without_facts_offers_no_edits(self):
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert '"op": "end"' not in prompt and '"replaces"' not in prompt

    def test_prompt_omits_kg_section_when_no_existing_facts(self):
        """No existing_facts → no KG section in the prompt."""
        prompt = build_memory_extraction_prompt(
            "alice", "data", None, "2026-01-28", existing_facts=None
        )
        assert "knowledge graph" not in prompt.lower() or "Existing knowledge graph" not in prompt

    def test_prompt_includes_object_length_constraint(self):
        """Prompt should constrain object value length explicitly."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "10 words" in prompt or "under 10" in prompt or "max" in prompt.lower()

    def test_prompt_includes_decided_expiry_guidance(self):
        """Prompt should tell LLM to set valid_until on one-time `decided` facts."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "decided" in prompt
        # Some hint about one-time / cancellation / aging out via valid_until
        assert "one-time" in prompt.lower() or "age out" in prompt.lower() or "cancellation" in prompt.lower()

    def test_prompt_includes_source_ref_field(self):
        """FACTS schema should mention source_ref so the LLM attaches a task id."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "source_ref" in prompt

    def test_prompt_includes_new_predicates(self):
        """Expanded predicate vocabulary (item 5)."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        for pred in ("has_family_member", "traveled_to", "completed", "has_scheduled_procedure", "interested_in"):
            assert pred in prompt, f"Predicate '{pred}' missing from prompt"

    def test_appointment_predicate_dropped(self):
        """has_appointment was retired (ISSUE-089) — calendar owns scheduled-event dates."""
        assert "has_appointment" not in SUGGESTED_PREDICATES
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "has_appointment" not in prompt

    def test_prompt_forbids_calendar_event_dates_in_kg(self):
        """Prompt must steer the model away from duplicating calendar dates in KG facts."""
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        assert "Calendar-managed events" in prompt
        assert "calendar is the sole authority" in prompt
        assert "has_scheduled_procedure" in prompt


class TestProcessUserSleepCycle:
    def test_skips_when_no_interactions(self, mount_config, db_path):
        with db.get_db(db_path) as conn:
            result = process_user_sleep_cycle(mount_config, conn, "alice")
        assert result is False

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_writes_memory_file(self, mock_run, mount_config, db_path):
        mock_run.return_value = (True, "- Discussed project Alpha (2026-01-28)\n")

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Tell me about project Alpha", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Project Alpha is going well.")

            result = process_user_sleep_cycle(mount_config, conn, "alice")

        assert result is True

        # Verify a file was written. What it is named is TestSleepCycleDating's
        # business; this test only cares that the write happened.
        context_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        written = list(context_dir.glob("*.md"))
        assert len(written) == 1
        assert "project Alpha" in written[0].read_text()

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_no_file_when_no_new_memories(self, mock_run, mount_config, db_path):
        mock_run.return_value = (True, NO_NEW_MEMORIES)

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Hello", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Hi there!")

            result = process_user_sleep_cycle(mount_config, conn, "alice")

        assert result is False
        memories_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        assert not memories_dir.exists() or not any(
            f.name.endswith(".md")
            for f in memories_dir.iterdir()
        )

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_updates_state(self, mock_run, mount_config, db_path):
        mock_run.return_value = (True, "- New memory (2026-01-28)\n")

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Test", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            process_user_sleep_cycle(mount_config, conn, "alice")

            last_run, last_task = db.get_sleep_cycle_last_run(conn, "alice")
            assert last_run is not None
            assert last_task == t

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_handles_cli_failure(self, mock_run, mount_config, db_path):
        mock_run.return_value = (False, "")

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Test", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            result = process_user_sleep_cycle(mount_config, conn, "alice")

        assert result is False

    def test_extraction_routes_through_make_brain(self, mount_config, db_path):
        """The user sleep cycle must invoke `make_brain(config.brain).execute(req)`,
        not bypass it with a direct subprocess call."""
        from istota.brain import BrainResult
        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Test", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            with patch("istota.memory.sleep_cycle.make_brain") as mock_make_brain:
                mock_make_brain.return_value.execute.return_value = BrainResult(
                    success=True,
                    result_text="- A memory\n",
                )
                process_user_sleep_cycle(mount_config, conn, "alice")
                mock_make_brain.assert_called()
                # The BrainRequest should have empty allowed_tools (no tools, no
                # streaming) to keep the call privileged + text-only.
                req = mock_make_brain.return_value.execute.call_args[0][0]
                assert req.allowed_tools == []
                assert req.streaming is False
                assert req.tool_server_wrap is None
                assert req.on_progress is None
                assert req.cancel_check is None

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_skips_write_when_no_bullets_in_memories(self, mock_run, mount_config, db_path):
        """If MEMORIES section has no bullet points, treat as malformed and skip write (item 2)."""
        mock_run.return_value = (True, "Memory extraction complete. Saved to disk.")

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Test", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")
            result = process_user_sleep_cycle(mount_config, conn, "alice")

        assert result is False
        memories_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        date_str = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%d")
        assert not (memories_dir / f"{date_str}.md").exists() if memories_dir.exists() else True

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_passes_source_task_id_from_source_ref(self, mock_run, mount_config, db_path):
        """source_ref in FACTS JSON should propagate to add_fact(source_task_id=...) (item 3)."""
        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="I'm allergic to eggs", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Noted.")

            output = (
                "MEMORIES:\n- A note (2026-01-28, ref:%d)\n\n"
                "FACTS:\n"
                '[{"subject": "alice", "predicate": "allergic_to", "object": "eggs", "source_ref": %d}]\n\n'
                "TOPICS:\n{}"
            ) % (t, t)
            mock_run.return_value = (True, output)

            process_user_sleep_cycle(mount_config, conn, "alice")

            # The extracted fact should have source_task_id set to the task id
            row = conn.execute(
                "SELECT source_task_id FROM knowledge_facts WHERE user_id=? AND predicate='allergic_to'",
                ("alice",),
            ).fetchone()
            assert row is not None
            assert row[0] == t

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_extraction_prompt_receives_existing_kg_facts(self, mock_run, mount_config, db_path):
        """process_user_sleep_cycle should load current facts and pass them into the prompt (item 1)."""
        from istota.memory.knowledge_graph import add_fact, ensure_table

        mock_run.return_value = (True, "- A new memory (2026-01-28, ref:1)\n")

        with db.get_db(db_path) as conn:
            ensure_table(conn)
            add_fact(conn, "alice", subject="alice", predicate="works_at", object_val="acme")

            t = db.create_task(conn, prompt="Test", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            process_user_sleep_cycle(mount_config, conn, "alice")

        # The brain was called once for extraction; check that the prompt
        # included the existing KG fact.
        call_prompt = mock_run.call_args.args[1]
        assert "alice works_at acme" in call_prompt

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_dated_filename_uses_user_timezone(self, mock_run, mount_config, db_path):
        """Filename should reflect the user's calendar day, not the server's."""
        mock_run.return_value = (True, "- A memory\n")
        # Configure a user in a far-east tz so server-local UTC and user-local
        # date differ for some hours of the day. This test asserts that the
        # written file name matches the user-local date, regardless of when
        # the test happens to run.
        mount_config.users["alice"] = UserConfig(timezone="Pacific/Kiritimati")  # UTC+14

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Test", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")

            process_user_sleep_cycle(mount_config, conn, "alice")

        context_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        # The window midpoint, in the user's zone — half a 24h lookback back
        # from now (ISSUE-470).
        expected_date = (
            datetime.now(ZoneInfo("Pacific/Kiritimati")) - timedelta(hours=12)
        ).strftime("%Y-%m-%d")
        assert (context_dir / f"{expected_date}.md").exists()


class TestCleanupOldMemoryFiles:
    def test_deletes_old_files(self, mount_config):
        context_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        context_dir.mkdir(parents=True)

        # Create old file
        old_date = (datetime.now() - timedelta(days=100)).strftime("%Y-%m-%d")
        (context_dir / f"{old_date}.md").write_text("old memory")

        # Create recent file
        recent_date = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
        (context_dir / f"{recent_date}.md").write_text("recent memory")

        deleted = cleanup_old_memory_files(mount_config, "alice", 90)

        assert deleted == 1
        assert not (context_dir / f"{old_date}.md").exists()
        assert (context_dir / f"{recent_date}.md").exists()

    def test_preserves_non_dated_files(self, mount_config):
        memories_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        memories_dir.mkdir(parents=True)

        (memories_dir / "readme.md").write_text("not a dated file")

        old_date = (datetime.now() - timedelta(days=200)).strftime("%Y-%m-%d")
        (memories_dir / f"{old_date}.md").write_text("old")

        cleanup_old_memory_files(mount_config, "alice", 90)

        assert (memories_dir / "readme.md").exists()

    def test_returns_zero_when_no_dir(self, mount_config):
        deleted = cleanup_old_memory_files(mount_config, "alice", 90)
        assert deleted == 0

    def test_skips_cleanup_when_retention_zero(self, mount_config):
        context_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        context_dir.mkdir(parents=True)

        old_date = (datetime.now() - timedelta(days=200)).strftime("%Y-%m-%d")
        (context_dir / f"{old_date}.md").write_text("old memory")

        deleted = cleanup_old_memory_files(mount_config, "alice", 0)

        assert deleted == 0
        assert (context_dir / f"{old_date}.md").exists()

    def test_cutoff_uses_user_timezone(self, mount_config):
        # Sleep cycle writes filenames in the user's tz; cleanup must use
        # the same tz when computing the cutoff or the boundary day can
        # be evicted ~1 day too early/late.
        mount_config.users["alice"] = UserConfig(timezone="Pacific/Kiritimati")
        context_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        context_dir.mkdir(parents=True)

        user_tz = ZoneInfo("Pacific/Kiritimati")
        # `today` in the user's tz must NOT be deleted with retention=1.
        today_user = datetime.now(user_tz).strftime("%Y-%m-%d")
        (context_dir / f"{today_user}.md").write_text("today")
        # A clearly-old file should still be deleted.
        old_date = (datetime.now(user_tz) - timedelta(days=10)).strftime("%Y-%m-%d")
        (context_dir / f"{old_date}.md").write_text("old")

        deleted = cleanup_old_memory_files(mount_config, "alice", 1)

        assert deleted == 1
        assert (context_dir / f"{today_user}.md").exists()
        assert not (context_dir / f"{old_date}.md").exists()


class TestSleepCycleChunkCleanup:
    """Item 4: the daily retention pass prunes old ephemeral memory_chunks
    (ISSUE-1079 moved it out of the extraction)."""

    @patch("istota.memory.search.cleanup_old_chunks")
    def test_chunk_cleanup_called_when_retention_set(
        self, mock_cleanup, mount_config, db_path
    ):
        mount_config.sleep_cycle.memory_retention_days = 90
        mock_cleanup.return_value = 0

        with db.get_db(db_path) as conn:
            maintain_user_memory(mount_config, conn, "alice")

        assert mock_cleanup.called
        # Args: (conn, user_id, retention_days)
        args = mock_cleanup.call_args.args
        assert args[1] == "alice"
        assert args[2] == 90

    @patch("istota.memory.search.cleanup_old_chunks")
    def test_chunk_cleanup_skipped_when_retention_zero(
        self, mock_cleanup, mount_config, db_path
    ):
        mount_config.sleep_cycle.memory_retention_days = 0

        with db.get_db(db_path) as conn:
            maintain_user_memory(mount_config, conn, "alice")

        mock_cleanup.assert_not_called()


class TestSleepCycleKGAuditCleanup:
    """KG audit pruning runs on its own knob, not memory_retention_days."""

    @patch("istota.memory.knowledge_graph.cleanup_old_audit_rows")
    def test_audit_cleanup_runs_when_memory_retention_zero(
        self, mock_cleanup, mount_config, db_path
    ):
        # Default deployments have memory_retention_days=0 (unlimited),
        # but the KG audit table must still be pruned.
        mount_config.sleep_cycle.memory_retention_days = 0
        mount_config.sleep_cycle.knowledge_graph_audit_retention_days = 365
        mock_cleanup.return_value = 0

        with db.get_db(db_path) as conn:
            maintain_user_memory(mount_config, conn, "alice")

        assert mock_cleanup.called
        args = mock_cleanup.call_args.args
        assert args[1] == "alice"
        assert args[2] == 365

    @patch("istota.memory.knowledge_graph.cleanup_old_audit_rows")
    def test_audit_cleanup_skipped_when_audit_retention_zero(
        self, mock_cleanup, mount_config, db_path
    ):
        mount_config.sleep_cycle.memory_retention_days = 90
        mount_config.sleep_cycle.knowledge_graph_audit_retention_days = 0

        with db.get_db(db_path) as conn:
            maintain_user_memory(mount_config, conn, "alice")

        mock_cleanup.assert_not_called()


class TestCheckSleepCycles:
    def test_skips_when_disabled(self, mount_config, db_path):
        mount_config.sleep_cycle = SleepCycleConfig(enabled=False)
        mount_config.users = {"alice": UserConfig(display_name="Alice")}

        with db.get_db(db_path) as conn:
            result = check_sleep_cycles(conn, mount_config)

        assert result == []

    @patch("istota.memory.sleep_cycle.process_user_sleep_cycle")
    def test_runs_when_due(self, mock_process, mount_config, db_path):
        mock_process.return_value = True

        mount_config.sleep_cycle = SleepCycleConfig(
            enabled=True,
            cron="* * * * *",  # every minute = always due
        )
        mount_config.users = {
            "alice": UserConfig(display_name="Alice", timezone="UTC")
        }

        with db.get_db(db_path) as conn:
            result = check_sleep_cycles(conn, mount_config)

        assert "alice" in result
        mock_process.assert_called_once()

    @patch("istota.memory.sleep_cycle.process_user_sleep_cycle")
    def test_does_not_run_when_not_due(self, mock_process, mount_config, db_path):
        mount_config.sleep_cycle = SleepCycleConfig(
            enabled=True,
            cron="0 2 * * *",  # 2am
        )
        mount_config.users = {
            "alice": UserConfig(display_name="Alice", timezone="UTC")
        }

        # Set last run to now (so next run is tomorrow 2am)
        with db.get_db(db_path) as conn:
            db.set_sleep_cycle_last_run(conn, "alice", None)

            check_sleep_cycles(conn, mount_config)

        # Whether it ran depends on current time, but mock verifies no unexpected calls
        # The important thing is no exception is raised

    @patch("istota.memory.sleep_cycle.process_user_sleep_cycle")
    def test_handles_process_error_gracefully(self, mock_process, mount_config, db_path):
        mock_process.side_effect = Exception("Something went wrong")

        mount_config.sleep_cycle = SleepCycleConfig(
            enabled=True,
            cron="* * * * *",
        )
        mount_config.users = {
            "alice": UserConfig(display_name="Alice", timezone="UTC")
        }

        with db.get_db(db_path) as conn:
            # Should not raise
            result = check_sleep_cycles(conn, mount_config)

        assert result == []


# ---------------------------------------------------------------------------
# TestMemoryProvenance
# ---------------------------------------------------------------------------


class TestMemoryProvenance:
    def test_extraction_prompt_includes_ref_format(self):
        prompt = build_memory_extraction_prompt("alice", "some data", None, "2026-01-28")
        assert "ref:" in prompt

    def test_extraction_prompt_example_has_task_ref(self):
        prompt = build_memory_extraction_prompt("alice", "data", None, "2026-01-28")
        # The prompt should show examples like (2026-01-28, ref:1234)
        assert "ref:1234" in prompt


# ---------------------------------------------------------------------------
# TestCurateUserMemory (op-based curation)
# ---------------------------------------------------------------------------


def _setup_curation_fixture(mount_config, *, existing_user_md: str | None = None) -> tuple:
    """Create dated memories + (optionally) an existing USER.md. Returns (config_dir, memories_dir)."""
    memories_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
    memories_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    (memories_dir / f"{today}.md").write_text("- Prefers Python over JS\n")
    config_dir = mount_config.workspace_path / "Users" / "alice" / "istota" / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    if existing_user_md is not None:
        (config_dir / "USER.md").write_text(existing_user_md)
    return config_dir, memories_dir


class TestSidecarMigrationRunsUnconditionally:
    """The pre-KV sidecars have to be imported and removed on every
    deployment, not only where nightly curation is switched on.

    `curate_user_memory` is opt-in and off by default, but the runtime `memory`
    CLI wrote all three sidecars regardless — every entry on the deployment
    that prompted this change has `source: "runtime"`. Putting the migration
    behind the curation flag would strand the files on exactly the
    installations that have them.
    """

    def _sidecar(self, mount_config, body):
        from istota.memory.curation.audit import legacy_audit_sidecar_path
        path = legacy_audit_sidecar_path(mount_config, "alice")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        return path

    def test_migrates_with_curation_off(self, mount_config, db_path):
        from istota.memory.curation.audit import read_audit_entries

        mount_config.sleep_cycle.curate_user_memory = False
        path = self._sidecar(
            mount_config,
            '{"ts": "2026-08-01T00:00:00Z", "applied": [1], "rejected": []}\n',
        )
        with db.get_db(db_path) as conn:
            process_user_sleep_cycle(mount_config, conn, "alice")

        assert not path.exists()
        assert len(read_audit_entries(mount_config, "alice")) == 1

    def test_a_second_pass_does_not_duplicate(self, mount_config, db_path):
        from istota.memory.curation.audit import read_audit_entries

        mount_config.sleep_cycle.curate_user_memory = False
        self._sidecar(
            mount_config,
            '{"ts": "2026-08-01T00:00:00Z", "applied": [1], "rejected": []}\n',
        )
        with db.get_db(db_path) as conn:
            process_user_sleep_cycle(mount_config, conn, "alice")
            process_user_sleep_cycle(mount_config, conn, "alice")
        assert len(read_audit_entries(mount_config, "alice")) == 1


class TestCurateUserMemory:
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_writes_updated_user_md_when_ops_applied(self, mock_run, mount_config):
        mount_config.sleep_cycle.curate_user_memory = True
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md="## Preferences\n- Likes vim\n"
        )
        mock_run.return_value = (True, '{"ops": [{"op": "append", "heading": "Preferences", "line": "- Prefers Python over JS"}]}')

        result = curate_user_memory(mount_config, "alice")
        assert result is True
        text = (config_dir / "USER.md").read_text()
        assert "- Likes vim" in text
        assert "- Prefers Python over JS" in text

    @patch("istota.memory.search.index_file")
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_all_noop_ops_does_not_rewrite_even_with_drift(
        self, mock_run, mock_index, mount_config, db_path
    ):
        """USER.md with formatting drift (trailing whitespace on heading) +
        an op that dedups to a no-op must NOT trigger a write — otherwise
        the parse/serialize round-trip would silently rewrite the file
        every night until it matches the canonical form.
        """
        mount_config.sleep_cycle.curate_user_memory = True
        # Note the trailing whitespace on the heading and the missing trailing
        # newline — both formatting quirks the serializer normalizes away.
        drift_md = "## Preferences  \n- Likes vim"
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md=drift_md
        )
        # The op deduplicates against the existing bullet → noop_dup outcome.
        mock_run.return_value = (True, '{"ops": [{"op": "append", "heading": "Preferences", "line": "- Likes vim"}]}')
        with db.get_db(db_path) as conn:
            result = curate_user_memory(mount_config, "alice", conn=conn)

        assert result is False
        # File untouched (still has the drift)
        assert (config_dir / "USER.md").read_text() == drift_md
        # No re-index either
        mock_index.assert_not_called()

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_remove_in_a_pinned_section_is_rejected_and_audited(
        self, mock_run, mount_config
    ):
        from istota.memory.curation.audit import read_audit_entries

        mount_config.sleep_cycle.curate_user_memory = True
        original = (
            "## The desk <!-- pinned -->\n- Escalate invoices to the owner\n\n"
            "## Preferences\n- Likes vim\n"
        )
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md=original
        )
        mock_run.return_value = (True, json.dumps({"ops": [
            {"op": "remove", "heading": "The desk <!-- pinned -->",
             "match": "escalate invoices"},
        ]}))

        result = curate_user_memory(mount_config, "alice")

        assert result is False
        assert (config_dir / "USER.md").read_text() == original
        entries = read_audit_entries(mount_config, "alice")
        rejected = [r for e in entries for r in e.get("rejected", [])]
        assert [r["reason"] for r in rejected] == ["pinned_section"]
        assert entries[-1]["source"] == "nightly"
        assert entries[-1]["applied"] == []

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_an_unreadable_answer_is_logged_without_its_text(
        self, mock_run, mount_config, caplog
    ):
        """It can quote the facts the prompt carried."""
        _setup_curation_fixture(mount_config, existing_user_md="## A\n- a\n")
        mock_run.return_value = (True, "Alice moved to Warsaw, so nothing to do")

        assert curate_user_memory(mount_config, "alice") is False
        assert "JSON parse failed for alice" in caplog.text
        assert "Warsaw" not in caplog.text

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_empty_ops_response_does_not_touch_file(self, mock_run, mount_config):
        mount_config.sleep_cycle.curate_user_memory = True
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md="## Preferences\n- Likes vim\n"
        )
        original = (config_dir / "USER.md").read_text()
        mock_run.return_value = (True, '{"ops": []}')

        result = curate_user_memory(mount_config, "alice")
        assert result is False
        assert (config_dir / "USER.md").read_text() == original

    @patch("istota.memory.search.index_file")
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_empty_ops_response_does_not_reindex(
        self, mock_run, mock_index, mount_config, db_path
    ):
        mount_config.sleep_cycle.curate_user_memory = True
        _setup_curation_fixture(mount_config, existing_user_md="## A\n- a\n")
        mock_run.return_value = (True, '{"ops": []}')

        with db.get_db(db_path) as conn:
            curate_user_memory(mount_config, "alice", conn=conn)
        mock_index.assert_not_called()

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_the_prompt_carries_the_users_skill_overlay_inventory(
        self, mock_run, mount_config
    ):
        """The wiring, not the renderer: this is the assertion that dies if
        `curate_user_memory` stops reading the overlay directory. Without it
        the whole sleep-cycle half of the feature can be deleted and the suite
        stays green, since every other test calls the two pieces directly.

        The curator is shown that a topic is handled elsewhere — otherwise it
        re-adds to USER.md, a week later, exactly the rules that moved out of
        it into a skill overlay.
        """
        mount_config.sleep_cycle.curate_user_memory = True
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md="## A\n- a\n"
        )
        overlays = config_dir / "skills"
        overlays.mkdir()
        (overlays / "developer.md").write_text("- Rebase, never merge.\n")
        mock_run.return_value = (True, '{"ops": []}')

        curate_user_memory(mount_config, "alice")

        prompt = mock_run.call_args.args[1]
        assert "## Skill overlays" in prompt
        assert "- developer: 1 line" in prompt
        # Names and counts only: the body never reaches the curator.
        assert "Rebase" not in prompt

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_the_overlay_section_is_absent_with_no_overlay_directory(
        self, mock_run, mount_config
    ):
        mount_config.sleep_cycle.curate_user_memory = True
        _setup_curation_fixture(mount_config, existing_user_md="## A\n- a\n")
        mock_run.return_value = (True, '{"ops": []}')

        curate_user_memory(mount_config, "alice")
        assert "Skill overlays" not in mock_run.call_args.args[1]

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_invalid_json_returns_false(self, mock_run, mount_config):
        mount_config.sleep_cycle.curate_user_memory = True
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md="## A\n- a\n"
        )
        mock_run.return_value = (True, "garbage not json")
        result = curate_user_memory(mount_config, "alice")
        assert result is False

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_json_with_fences_is_unwrapped(self, mock_run, mount_config):
        mount_config.sleep_cycle.curate_user_memory = True
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md="## Preferences\n- Likes vim\n"
        )
        mock_run.return_value = (True, '```json\n{"ops": [{"op": "append", "heading": "Preferences", "line": "- New thing"}]}\n```')
        result = curate_user_memory(mount_config, "alice")
        assert result is True
        assert "- New thing" in (config_dir / "USER.md").read_text()

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_symlink_at_user_md_is_not_written_through(
        self, mock_run, mount_config, tmp_path, caplog
    ):
        """ISSUE-339. The curator runs unattended at night with the daemon's
        filesystem view, and it is the one writer of USER.md that no user is
        watching. A link planted from inside the sandbox turned tonight's
        serialized document into a write to a path of the model's choosing.

        The victim carries the heading the op targets, because without that the
        op is rejected as `heading_missing` and nothing is written either way —
        the test would then pass against the unfixed code. The log assertion is
        what pins *which* guard stopped it: the hardened read refuses first, so
        an assertion on the victim's bytes alone cannot tell this apart from
        the op simply not applying.
        """
        mount_config.sleep_cycle.curate_user_memory = True
        victim = tmp_path / "victim.md"
        original = "## Preferences\n- Likes vim\n"
        victim.write_text(original)
        config_dir, _ = _setup_curation_fixture(mount_config)
        (config_dir / "USER.md").symlink_to(victim)
        mock_run.return_value = (True, '{"ops": [{"op": "append", "heading": "Preferences", "line": "- planted"}]}')

        with caplog.at_level(logging.WARNING, logger="istota.sleep_cycle"):
            assert curate_user_memory(mount_config, "alice") is False
        assert "user_md_unreadable" in caplog.text
        assert "overlay_is_a_symlink" in caplog.text
        assert victim.read_text() == original
        # The brain is never asked: the refusal precedes the LLM call, so a
        # planted link costs nothing rather than costing a curation round.
        mock_run.assert_not_called()

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_an_unreadable_user_md_is_never_curated_over(
        self, mock_run, mount_config, caplog
    ):
        """The must-fix ISSUE-339's review turned up, reproduced.

        `current = read_user_memory_v2(...) or ""` collapsed *refused* into
        *empty*. The post-LLM sha guard then compared a refusal against a
        refusal — equal by construction — and the ops were serialized over a
        healthy file: a 1.26 MB USER.md came back as 456 bytes with the run
        reporting success. Over the cap is the reachable trigger, because the
        directory is bound read-write into the user's own sandbox, so a task
        can pad its own USER.md and the unattended curator erases it that night.
        """
        from istota.storage import USER_CONFIG_READ_CAP_BYTES

        mount_config.sleep_cycle.curate_user_memory = True
        config_dir, _ = _setup_curation_fixture(mount_config)
        body = "## Preferences\n- Likes vim\n" + ("x" * USER_CONFIG_READ_CAP_BYTES)
        (config_dir / "USER.md").write_text(body)
        mock_run.return_value = (True, '{"ops": [{"op": "add_heading", "heading": "New", "lines": ["- planted"]}]}')

        with caplog.at_level(logging.WARNING, logger="istota.sleep_cycle"):
            assert curate_user_memory(mount_config, "alice") is False
        assert "user_md_unreadable" in caplog.text
        assert (config_dir / "USER.md").read_text() == body

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_the_write_is_refused_when_user_md_is_swapped_under_the_lock(
        self, mock_run, mount_config, tmp_path, caplog
    ):
        """Reaches `write_regular_file`'s refusal, which no other test does.

        The read succeeds, the brain answers, and the inode is replaced only
        once the curator is past both reads — which is the one ordering that
        exercises the writer's own guard rather than the reader's.
        """
        mount_config.sleep_cycle.curate_user_memory = True
        victim = tmp_path / "victim.md"
        victim.write_text("untouched")
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md="## Preferences\n- Likes vim\n"
        )
        user_md = config_dir / "USER.md"

        real_write = sleep_cycle_module.write_regular_file

        def swap_then_write(path, text, **kwargs):
            # The write is a name in the config dir's descriptor (ISSUE-981).
            if os.path.basename(path) == "USER.md" and user_md.exists() and not user_md.is_symlink():
                user_md.unlink()
                user_md.symlink_to(victim)
            return real_write(path, text, **kwargs)

        mock_run.return_value = (True, '{"ops": [{"op": "append", "heading": "Preferences", "line": "- new fact"}]}')
        with patch.object(sleep_cycle_module, "write_regular_file", swap_then_write):
            with caplog.at_level(logging.WARNING, logger="istota.sleep_cycle"):
                assert curate_user_memory(mount_config, "alice") is False

        assert "user_md_not_written" in caplog.text
        assert victim.read_text() == "untouched"

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_subprocess_timeout_returns_false(self, mock_run, mount_config):
        mount_config.sleep_cycle.curate_user_memory = True
        _setup_curation_fixture(mount_config, existing_user_md="## A\n- a\n")
        # Brain helper collapses timeouts (and other failures) into (False, "").
        mock_run.return_value = (False, "")
        result = curate_user_memory(mount_config, "alice")
        assert result is False

    @patch("istota.memory.search.index_file")
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_reindexes_user_md_when_ops_applied(
        self, mock_run, mock_index, mount_config, db_path
    ):
        mount_config.sleep_cycle.curate_user_memory = True
        _setup_curation_fixture(mount_config, existing_user_md="## Preferences\n- old\n")
        mock_run.return_value = (True, '{"ops": [{"op": "append", "heading": "Preferences", "line": "- New durable fact"}]}')
        with db.get_db(db_path) as conn:
            result = curate_user_memory(mount_config, "alice", conn=conn)
        assert result is True
        assert mock_index.called
        call = mock_index.call_args
        args = call.args
        kwargs = call.kwargs
        # signature: index_file(conn, user_id, file_path, content, source_type)
        assert (args[1] if len(args) > 1 else kwargs.get("user_id")) == "alice"
        passed_source_type = args[4] if len(args) > 4 else kwargs.get("source_type")
        assert passed_source_type == "user_memory"
        passed_content = args[3] if len(args) > 3 else kwargs.get("content")
        assert "New durable fact" in passed_content

    @patch("istota.memory.search.index_file")
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_reindex_failure_does_not_break_curation(
        self, mock_run, mock_index, mount_config, db_path
    ):
        mount_config.sleep_cycle.curate_user_memory = True
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md="## A\n- a\n"
        )
        mock_run.return_value = (True, '{"ops": [{"op": "append", "heading": "A", "line": "- new"}]}')
        mock_index.side_effect = Exception("vec extension borked")
        with db.get_db(db_path) as conn:
            result = curate_user_memory(mount_config, "alice", conn=conn)
        assert result is True
        assert "- new" in (config_dir / "USER.md").read_text()

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_audit_log_written_for_applied_ops(self, mock_run, mount_config):
        mount_config.sleep_cycle.curate_user_memory = True
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md="## A\n- a\n"
        )
        mock_run.return_value = (True, '{"ops": [{"op": "append", "heading": "A", "line": "- new"}]}')
        curate_user_memory(mount_config, "alice")
        from istota.memory.curation.audit import read_audit_entries
        entries = read_audit_entries(mount_config, "alice")
        assert entries
        entry = entries[0]
        assert entry["user_id"] == "alice"
        assert any(a["op"]["op"] == "append" for a in entry["applied"])
        # And nothing landed beside USER.md.
        assert not list(config_dir.glob("USER.md.*"))

    @patch("istota.memory.sleep_cycle._post_curation_summary")
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_log_channel_summary_posted_when_ops_applied_and_configured(
        self, mock_run, mock_post, mount_config
    ):
        mount_config.sleep_cycle.curate_user_memory = True
        mount_config.sleep_cycle.curation_log_summary = True
        _setup_curation_fixture(mount_config, existing_user_md="## A\n- a\n")
        mock_run.return_value = (True, '{"ops": [{"op": "append", "heading": "A", "line": "- new"}]}')
        result = curate_user_memory(mount_config, "alice")
        assert result is True
        assert mock_post.called

    @patch("istota.notifications.delivery.send_notification")
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_the_summary_counts_every_kind_of_edit(self, mock_run, mock_send, mount_config):
        mount_config.users = {"alice": UserConfig(log_channel="room1")}
        _setup_curation_fixture(
            mount_config, existing_user_md="## Life\n- Lives in Lisbon\n- Rows\n\n## Old\n- x\n",
        )
        mock_run.return_value = (True, json.dumps({"ops": [
            {"op": "replace", "heading": "Life", "match": "lisbon", "line": "Lives in Warsaw"},
            {"op": "replace", "heading": "Life", "match": "no such line", "line": "y"},
            {"op": "remove", "heading": "Life", "match": "rows"},
            {"op": "remove_heading", "heading": "Old"},
        ]}))
        assert curate_user_memory(mount_config, "alice") is True
        assert mock_send.call_args.args[2] == (
            "USER.md curated: +0 appended, 1 rewritten, -1 removed, "
            "+0 new headings, -1 removed headings"
        )

    @patch("istota.memory.sleep_cycle._post_curation_summary")
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_log_channel_summary_skipped_when_disabled(
        self, mock_run, mock_post, mount_config
    ):
        mount_config.sleep_cycle.curate_user_memory = True
        mount_config.sleep_cycle.curation_log_summary = False
        _setup_curation_fixture(mount_config, existing_user_md="## A\n- a\n")
        mock_run.return_value = (True, '{"ops": [{"op": "append", "heading": "A", "line": "- new"}]}')
        curate_user_memory(mount_config, "alice")
        mock_post.assert_not_called()

    def test_returns_false_when_no_dated_memories(self, mount_config):
        result = curate_user_memory(mount_config, "alice")
        assert result is False

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_curation_called_from_sleep_cycle(self, mock_run, mount_config, db_path):
        """Verify curate_user_memory is called when enabled in process_user_sleep_cycle."""
        mount_config.sleep_cycle.curate_user_memory = True
        # First call: extraction, second call: curation
        mock_run.side_effect = [
            (True, "- Memory from today\n"),
            (True, '{"ops": []}'),
        ]
        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Test", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")
            process_user_sleep_cycle(mount_config, conn, "alice")
        # Should have been called twice: once for extraction, once for curation
        assert mock_run.call_count == 2

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_curation_not_called_when_disabled(self, mock_run, mount_config, db_path):
        """Verify curate_user_memory is NOT called when disabled."""
        mount_config.sleep_cycle.curate_user_memory = False
        mock_run.return_value = (True, "- Memory\n")
        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Test", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Done")
            process_user_sleep_cycle(mount_config, conn, "alice")
        # Only one call: extraction. No curation.
        assert mock_run.call_count == 1


class TestParseStructuredExtraction:
    def test_plain_text_fallback(self):
        """Output without structured markers is treated as plain memories."""
        output = "- Memory one (2026-04-08, ref:1)\n- Memory two (2026-04-08, ref:2)"
        memories, facts, topics, _playbooks = _parse_structured_extraction(output)
        assert "Memory one" in memories
        assert "Memory two" in memories
        assert facts == ""
        assert topics == {}

    def test_full_structured_output(self):
        output = """MEMORIES:
- Carol switched to FastAPI (2026-04-08, ref:1234)
- Prefers dark mode (2026-04-08, ref:1235)

FACTS:
[{"subject": "istota", "predicate": "uses_tech", "object": "fastapi"}]

TOPICS:
{"ref:1234": "tech", "ref:1235": "personal"}"""

        memories, facts, topics, _playbooks = _parse_structured_extraction(output)
        assert "Carol switched to FastAPI" in memories
        assert "Prefers dark mode" in memories
        assert facts == '[{"subject": "istota", "predicate": "uses_tech", "object": "fastapi"}]'
        assert topics == {"ref:1234": "tech", "ref:1235": "personal"}

    def test_memories_only_with_empty_facts(self):
        output = """MEMORIES:
- Just a memory (2026-04-08, ref:1)

FACTS:
[]

TOPICS:
{}"""

        memories, facts, topics, _playbooks = _parse_structured_extraction(output)
        assert "Just a memory" in memories
        assert facts == "[]"
        assert topics == {}

    def test_malformed_topics_json(self):
        output = """MEMORIES:
- A memory (2026-04-08, ref:1)

FACTS:
[{"subject": "carol", "predicate": "knows", "object": "python"}]

TOPICS:
broken json"""

        memories, facts, topics, _playbooks = _parse_structured_extraction(output)
        assert json.loads(facts)[0]["object"] == "python"
        assert topics == {}

    def test_missing_facts_section(self):
        output = """MEMORIES:
- A memory (2026-04-08, ref:1)

TOPICS:
{"ref:1": "tech"}"""

        memories, facts, topics, _playbooks = _parse_structured_extraction(output)
        assert "A memory" in memories
        assert facts == ""
        assert topics == {"ref:1": "tech"}

    def test_missing_topics_section(self):
        output = """MEMORIES:
- A memory (2026-04-08, ref:1)

FACTS:
[{"subject": "carol", "predicate": "knows", "object": "python"}]"""

        memories, facts, topics, _playbooks = _parse_structured_extraction(output)
        assert "A memory" in memories
        assert json.loads(facts)[0]["object"] == "python"
        assert topics == {}

    def test_a_marker_missing_in_front_of_the_memories(self):
        output = "- A memory (ref:1)\n\nFACTS:\n[]\n\nTOPICS:\n{}"
        memories, facts, _topics, _playbooks = _parse_structured_extraction(output)
        assert memories == "- A memory (ref:1)"
        assert facts == "[]"

    def test_an_empty_section_does_not_take_the_next_one(self):
        output = "MEMORIES:\n\nFACTS:\n\nTOPICS:\n{}"
        memories, facts, _topics, _playbooks = _parse_structured_extraction(output)
        assert memories == ""
        assert facts == ""

    def test_sections_in_another_order(self):
        output = "FACTS:\n[1]\n\nMEMORIES:\n- A memory (ref:1)"
        memories, facts, _topics, _playbooks = _parse_structured_extraction(output)
        assert memories == "- A memory (ref:1)"
        assert facts == "[1]"

    def test_fenced_topics_and_playbooks(self):
        output = (
            "MEMORIES:\n- A memory (ref:1)\n\n"
            'TOPICS:\n```json\n{"ref:1": "tech"}\n```\n\n'
            'PLAYBOOKS:\n```\n[{"title": "Open a PR", "steps": "1. clone"}]\n```'
        )
        _memories, _facts, topics, playbooks = _parse_structured_extraction(output)
        assert topics == {"ref:1": "tech"}
        assert [p["title"] for p in playbooks] == ["Open a PR"]


class TestTopicsPerChunk:
    def test_first_ref_wins_per_chunk(self):
        chunks = [
            "- Project Alpha is going great (2026-01-28, ref:1234)\n"
            "- Felix prefers vim (ref:1235)",
            "- Carol likes hiking (ref:1236)",
        ]
        topics = {"ref:1234": "tech", "ref:1235": "personal", "ref:1236": "personal"}
        assert _topics_per_chunk(chunks, topics) == ["tech", "personal"]

    def test_chunk_without_ref_gets_none(self):
        chunks = ["- Some bullet without a ref"]
        assert _topics_per_chunk(chunks, {"ref:1234": "tech"}) == [None]

    def test_unknown_ref_gets_none(self):
        chunks = ["- A bullet (ref:9999)"]
        assert _topics_per_chunk(chunks, {"ref:1234": "tech"}) == [None]

    def test_empty_topics_dict(self):
        chunks = ["- A bullet (ref:1234)"]
        assert _topics_per_chunk(chunks, {}) == [None]


class TestWindowsPerChunk:
    """ISSUE-109 #2 — episodic facts (those carrying a valid_until) propagate
    their close date to the memory chunk they were extracted from, so the chunk
    self-suppresses from retrieval once the episode is over. Conservative: a
    chunk with any non-episodic ref keeps standing (no window)."""

    def test_episodic_ref_assigns_window(self):
        chunks = ["- booked cat transport for the move (ref:1234)"]
        assert _windows_per_chunk(chunks, {"ref:1234": "2026-03-01"}) == ["2026-03-01"]

    def test_chunk_without_ref_gets_none(self):
        assert _windows_per_chunk(["- no ref bullet"], {"ref:1": "2026-01-01"}) == [None]

    def test_mixed_episodic_and_non_episodic_kept(self):
        # ref:2 isn't in the episodic map (durable or pure narrative) → keep.
        chunks = ["- episodic move detail (ref:1)\n- durable identity fact (ref:2)"]
        assert _windows_per_chunk(chunks, {"ref:1": "2026-01-01"}) == [None]

    def test_multiple_episodic_refs_take_latest_close(self):
        chunks = ["- a (ref:1)\n- b (ref:2)"]
        assert _windows_per_chunk(
            chunks, {"ref:1": "2026-01-01", "ref:2": "2026-05-01"}
        ) == ["2026-05-01"]

    def test_empty_windows_dict(self):
        assert _windows_per_chunk(["- a (ref:1)"], {}) == [None]


class TestEpisodeWindowFromStoredFact:
    """ISSUE-1112: a chunk's episode window comes from the stored fact, not
    from what `add_fact` returned that night. Only an end after today is a
    window; a fact that already ended sets none."""

    def _run(self, mock_run, mount_config, conn, words, fact):
        t = db.create_task(conn, prompt=words, user_id="alice")
        db.update_task_status(conn, t, "running")
        db.update_task_status(conn, t, "completed", result="Noted.")
        fact = dict(fact, source_ref=t)
        mock_run.return_value = (True, (
            f"MEMORIES:\n- Alice talked about {words} (ref:{t})\n\n"
            f"FACTS:\n{json.dumps([fact])}\n\nTOPICS:\n{{}}"
        ))
        assert process_user_sleep_cycle(mount_config, conn, "alice") is True
        return conn.execute(
            "SELECT valid_until FROM memory_chunks "
            "WHERE user_id = 'alice' AND source_type = 'memory_file'"
        ).fetchall()

    def _recalled(self, conn, query, now=None):
        from istota.memory.search import search
        return search(conn, "alice", query, now=now, vector=False)

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_fact_that_already_ended_sets_no_window(self, mock_run, mount_config, db_path):
        with db.get_db(db_path) as conn:
            rows = self._run(mock_run, mount_config, conn, "initech", {
                "subject": "alice", "predicate": "worked_at", "object": "initech",
                "valid_until": "2020-06-30",
            })
            assert [r[0] for r in rows] == [None]
            assert self._recalled(conn, "initech")

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_repeated_current_fact_takes_the_stored_window(
        self, mock_run, mount_config, db_path,
    ):
        from istota.memory.knowledge_graph import add_fact, ensure_table
        ends = (datetime.now().date() + timedelta(days=60)).isoformat()
        with db.get_db(db_path) as conn:
            ensure_table(conn)
            assert add_fact(
                conn, "alice", "alice", "visiting", "lisbon", valid_until=ends,
            ) is not None
            # The model repeats the fact without the end date it already has.
            rows = self._run(mock_run, mount_config, conn, "lisbon", {
                "subject": "alice", "predicate": "visiting", "object": "lisbon",
            })
            assert [r[0] for r in rows] == [ends]
            assert self._recalled(conn, "lisbon")
            after = (datetime.now().date() + timedelta(days=61)).isoformat()
            assert self._recalled(conn, "lisbon", now=after) == []

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_near_match_sets_its_own_window(self, mock_run, mount_config, db_path):
        """It is stored beside the fact it resembles, whose end is not its own."""
        from istota.memory.knowledge_graph import add_fact, ensure_table
        today = datetime.now().date()
        ends = (today + timedelta(days=30)).isoformat()
        with db.get_db(db_path) as conn:
            ensure_table(conn)
            add_fact(
                conn, "alice", "alice", "visiting", "lisbon old town",
                valid_until=(today + timedelta(days=60)).isoformat(),
            )
            rows = self._run(mock_run, mount_config, conn, "lisbon", {
                "subject": "alice", "predicate": "visiting", "object": "lisbon",
                "valid_until": ends,
            })
            assert [r[0] for r in rows] == [ends]

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_repeated_ended_fact_sets_no_window(self, mock_run, mount_config, db_path):
        from istota.memory.knowledge_graph import add_fact, ensure_table
        with db.get_db(db_path) as conn:
            ensure_table(conn)
            add_fact(
                conn, "alice", "alice", "worked_at", "initech",
                valid_until="2020-06-30",
            )
            rows = self._run(mock_run, mount_config, conn, "initech", {
                "subject": "alice", "predicate": "worked_at", "object": "initech",
                "valid_until": "2020-06-30",
            })
            assert [r[0] for r in rows] == [None]
            assert self._recalled(conn, "initech")

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_durable_fact_beside_a_repeated_episode_keeps_the_chunk(
        self, mock_run, mount_config, db_path,
    ):
        from istota.memory.knowledge_graph import add_fact, ensure_table
        ends = (datetime.now().date() + timedelta(days=60)).isoformat()
        with db.get_db(db_path) as conn:
            ensure_table(conn)
            add_fact(conn, "alice", "alice", "visiting", "lisbon", valid_until=ends)
            t = db.create_task(conn, prompt="acme and lisbon", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Noted.")
            facts = [
                {"subject": "alice", "predicate": "works_at", "object": "acme",
                 "source_ref": t},
                {"subject": "alice", "predicate": "visiting", "object": "lisbon",
                 "source_ref": t},
            ]
            mock_run.return_value = (True, (
                f"MEMORIES:\n- Alice started at Acme before Lisbon (ref:{t})\n\n"
                f"FACTS:\n{json.dumps(facts)}\n\nTOPICS:\n{{}}"
            ))
            assert process_user_sleep_cycle(mount_config, conn, "alice") is True
            rows = conn.execute(
                "SELECT valid_until, created_at, source_id FROM memory_chunks "
                "WHERE user_id = 'alice' AND source_type = 'memory_file'"
            ).fetchall()
            assert [r[0] for r in rows] == [None]
            # The day the memories are about, not the night they were written.
            assert [r[1] for r in rows] == [f"{os.path.basename(rows[0][2])[:10]} 00:00:00"]

    @pytest.mark.parametrize("began_days_ago", [5, None])
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_repeated_past_episode_takes_no_window_from_a_later_one(
        self, mock_run, mount_config, db_path, began_days_ago,
    ):
        """With no start, the later one is the row the past episode repeats."""
        from istota.memory.knowledge_graph import add_fact, ensure_table
        today = datetime.now().date()
        with db.get_db(db_path) as conn:
            ensure_table(conn)
            add_fact(
                conn, "alice", "alice", "visited", "porto",
                valid_from=(today - timedelta(days=began_days_ago)).isoformat()
                if began_days_ago else None,
                valid_until=(today + timedelta(days=10)).isoformat(),
            )
            add_fact(
                conn, "alice", "alice", "visited", "porto",
                valid_from="2024-05-01", valid_until="2024-05-10",
            )
            rows = self._run(mock_run, mount_config, conn, "porto", {
                "subject": "alice", "predicate": "visited", "object": "porto",
                "valid_from": "2024-05-01", "valid_until": "2024-05-10",
            })
            assert [r[0] for r in rows] == [None]

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_new_fact_ending_later_sets_its_window(self, mock_run, mount_config, db_path):
        ends = (datetime.now().date() + timedelta(days=30)).isoformat()
        with db.get_db(db_path) as conn:
            rows = self._run(mock_run, mount_config, conn, "porto", {
                "subject": "alice", "predicate": "interested_in",
                "object": "porto trip", "valid_until": ends,
            })
            assert [r[0] for r in rows] == [ends]
            after = (datetime.now().date() + timedelta(days=31)).isoformat()
            assert self._recalled(conn, "porto", now=after) == []


class TestUserMemoryObservability:
    def test_warn_below_threshold_is_silent(self, mount_config):
        """Below 8 KB, no notification fires."""
        from istota.memory.sleep_cycle import _maybe_warn_usermd_size, USER_MEMORY_SOFT_WARN_BYTES
        mount_config.users["alice"] = UserConfig(log_channel="logroom")
        with patch("istota.notifications.delivery.send_notification") as mock_send:
            _maybe_warn_usermd_size(mount_config, "alice", USER_MEMORY_SOFT_WARN_BYTES - 1)
            mock_send.assert_not_called()

    def test_warn_at_or_above_threshold_posts_to_log_channel(self, mount_config):
        from istota.memory.sleep_cycle import _maybe_warn_usermd_size, USER_MEMORY_SOFT_WARN_BYTES
        mount_config.users["alice"] = UserConfig(log_channel="logroom")
        with patch("istota.notifications.delivery.send_notification") as mock_send:
            _maybe_warn_usermd_size(mount_config, "alice", USER_MEMORY_SOFT_WARN_BYTES + 1)
            mock_send.assert_called_once()

    def test_warn_silent_without_log_channel(self, mount_config):
        """No log_channel → no notification, but logger still records."""
        from istota.memory.sleep_cycle import _maybe_warn_usermd_size, USER_MEMORY_SOFT_WARN_BYTES
        mount_config.users["alice"] = UserConfig()  # no log_channel
        with patch("istota.notifications.delivery.send_notification") as mock_send:
            _maybe_warn_usermd_size(mount_config, "alice", USER_MEMORY_SOFT_WARN_BYTES + 1)
            mock_send.assert_not_called()

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_audit_log_records_user_md_size(self, mock_run, mount_config):
        """The curation audit JSONL records USER.md size for growth tracking."""
        mount_config.sleep_cycle.curate_user_memory = True
        config_dir, _ = _setup_curation_fixture(
            mount_config, existing_user_md="## Preferences\n- Likes vim\n",
        )
        mock_run.return_value = (
            True,
            '{"ops": [{"op": "append", "heading": "Preferences", "line": "- Prefers Python over JS"}]}',
        )
        curate_user_memory(mount_config, "alice")

        from istota.memory.curation.audit import read_audit_entries
        entries = read_audit_entries(mount_config, "alice")
        assert entries
        last = entries[-1]
        assert "user_md_size_bytes" in last
        assert isinstance(last["user_md_size_bytes"], int)
        assert last["user_md_size_bytes"] > 0


class TestWindowDateStr:
    """The window date, not the run date (ISSUE-470)."""

    LA = ZoneInfo("America/Los_Angeles")

    def test_2am_run_dates_the_previous_day(self):
        now = datetime(2026, 9, 7, 2, 0, tzinfo=self.LA)
        assert _window_date_str(24, self.LA, now=now) == "2026-09-06"

    def test_short_lookback_dates_the_day_the_window_sits_in(self):
        # A 2h window at 02:00 is [00:00, 02:00] — wholly today, so today is
        # the right answer and the "previous day" rule does not apply.
        now = datetime(2026, 9, 7, 2, 0, tzinfo=self.LA)
        assert _window_date_str(2, self.LA, now=now) == "2026-09-07"

    def test_six_hour_lookback_still_reaches_back(self):
        now = datetime(2026, 9, 7, 2, 0, tzinfo=self.LA)
        assert _window_date_str(6, self.LA, now=now) == "2026-09-06"

    def test_naive_now_is_read_as_utc(self):
        assert _window_date_str(24, ZoneInfo("UTC"), now=datetime(2026, 9, 7, 2, 0)) == "2026-09-06"

    def test_midday_run_dates_today(self):
        now = datetime(2026, 9, 7, 14, 0, tzinfo=self.LA)
        assert _window_date_str(24, self.LA, now=now) == "2026-09-07"

    def test_now_is_converted_into_the_target_zone(self):
        # 03:00 UTC on the 7th is 20:00 on the 6th in LA; a 24h window from
        # there is mostly the 6th either way, but the zone must be applied
        # before the midpoint is taken, not after.
        now = datetime(2026, 9, 7, 3, 0, tzinfo=ZoneInfo("UTC"))
        assert _window_date_str(24, self.LA, now=now) == "2026-09-06"


class TestTaskTimestamp:
    def test_naive_utc_is_converted_and_labelled(self):
        assert (
            _task_timestamp("2026-09-07 01:43:20", ZoneInfo("America/Los_Angeles"))
            == "2026-09-06 18:43:20 PDT"
        )

    def test_utc_stays_utc_and_is_labelled(self):
        assert (
            _task_timestamp("2026-09-07 01:43:20", ZoneInfo("UTC"))
            == "2026-09-07 01:43:20 UTC"
        )

    def test_missing_timestamp_reads_unknown(self):
        assert _task_timestamp(None, ZoneInfo("UTC")) == "unknown"
        assert _task_timestamp("", ZoneInfo("UTC")) == "unknown"

    def test_unparseable_timestamp_passes_through(self):
        assert _task_timestamp("not a date", ZoneInfo("UTC")) == "not a date"


class TestDayDataTimestamps:
    def test_task_timestamps_carry_the_users_zone(self, mount_config, db_path):
        mount_config.users["alice"] = UserConfig(timezone="Asia/Tokyo")
        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Morning?", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Yes.")
            created_at = db.get_task(conn, t).created_at

            result = gather_day_data(mount_config, conn, "alice", 24, None)

        # The whole header, not just the zone abbreviation — a helper that
        # returned the bare string "JST" would satisfy the looser assertion.
        stamp = _task_timestamp(created_at, ZoneInfo("Asia/Tokyo"))
        assert stamp.endswith("JST")
        assert f"--- Task {t} (cli, {stamp}) ---" in result


class TestSleepCycleDating:
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_memory_file_is_named_for_the_window_not_the_run(
        self, mock_run, mount_config, db_path
    ):
        # A 48h lookback puts the window midpoint a full day back whatever the
        # clock says, so the pre-fix behaviour (today's date) is always wrong
        # here and the assertion never depends on when the test runs.
        mock_run.return_value = (True, "- Discussed project Alpha (2026-01-28)\n")
        mount_config.sleep_cycle.lookback_hours = 48

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Project Alpha?", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Going well.")

            assert process_user_sleep_cycle(mount_config, conn, "alice") is True

        expected = (
            datetime.now(ZoneInfo("UTC")) - timedelta(hours=24)
        ).strftime("%Y-%m-%d")
        context_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        assert (context_dir / f"{expected}.md").exists()

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_prompt_date_matches_the_window(self, mock_run, mount_config, db_path):
        mock_run.return_value = (True, "- Something (2026-01-28)\n")
        mount_config.sleep_cycle.lookback_hours = 48

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Anything?", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Sure.")

            process_user_sleep_cycle(mount_config, conn, "alice")

        expected = (
            datetime.now(ZoneInfo("UTC")) - timedelta(hours=24)
        ).strftime("%Y-%m-%d")
        prompt = mock_run.call_args[0][1]
        assert f"Date: {expected}" in prompt

    @patch("istota.memory.sleep_cycle._process_extracted_playbooks")
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_playbooks_are_stamped_with_the_run_date(
        self, mock_run, mock_playbooks, mount_config, db_path
    ):
        # `created:` on a playbook means when it was written, so it keeps
        # following the clock while the memory file follows the window.
        mock_run.return_value = (
            True,
            "MEMORIES:\n- Something (2026-01-28)\n\nPLAYBOOKS:\n"
            '[{"title": "Do a thing", "triggers": ["thing"], "steps": "1. Do it"}]\n',
        )
        mount_config.sleep_cycle.lookback_hours = 48
        mount_config.playbooks.enabled = True

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Anything?", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Sure.")

            process_user_sleep_cycle(mount_config, conn, "alice")

        today = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%d")
        assert mock_playbooks.call_args[0][4] == today


class TestDatedFileCollision:
    """Two runs landing on one date must not lose the earlier one (ISSUE-470).

    The window date makes collisions ordinary rather than exotic: the first
    post-fix run lands on the last pre-fix run's filename, and a catch-up run
    lands on the next scheduled run's. `gather_day_data` is bounded by
    `after_task_id`, so the second file is never a superset of the first.
    """

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_second_run_keeps_the_first_runs_bullets(
        self, mock_run, mount_config, db_path
    ):
        mount_config.sleep_cycle.lookback_hours = 48

        with db.get_db(db_path) as conn:
            t1 = db.create_task(conn, prompt="First", user_id="alice")
            db.update_task_status(conn, t1, "running")
            db.update_task_status(conn, t1, "completed", result="One.")

            mock_run.return_value = (True, "- The first thing (ref:1)\n")
            assert process_user_sleep_cycle(mount_config, conn, "alice") is True

            t2 = db.create_task(conn, prompt="Second", user_id="alice")
            db.update_task_status(conn, t2, "running")
            db.update_task_status(conn, t2, "completed", result="Two.")

            mock_run.return_value = (True, "- The second thing (ref:2)\n")
            assert process_user_sleep_cycle(mount_config, conn, "alice") is True

        context_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        written = list(context_dir.glob("*.md"))
        assert len(written) == 1, "both runs share one window date"
        text = written[0].read_text()
        assert "The first thing" in text
        assert "The second thing" in text

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_pre_existing_file_survives_the_first_run(
        self, mock_run, mount_config, db_path
    ):
        # The deploy-day case: yesterday's file is already on disk under the
        # date this run is about to compute.
        mock_run.return_value = (True, "- Written tonight (ref:1)\n")
        mount_config.sleep_cycle.lookback_hours = 48

        context_dir = mount_config.workspace_path / "Users" / "alice" / "memories"
        context_dir.mkdir(parents=True)
        stamp = (datetime.now(ZoneInfo("UTC")) - timedelta(hours=24)).strftime("%Y-%m-%d")
        (context_dir / f"{stamp}.md").write_text("- Written last night (ref:0)\n")

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Anything?", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Sure.")

            process_user_sleep_cycle(mount_config, conn, "alice")

        text = (context_dir / f"{stamp}.md").read_text()
        assert "Written last night" in text
        assert "Written tonight" in text


def _append_in(directory, name, text):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return _append_dated_memory(fd, name, text)
    finally:
        os.close(fd)


class TestAppendDatedMemory:
    def test_creates_the_file_when_absent(self, tmp_path):
        path = tmp_path / "2026-09-06.md"
        assert _append_in(tmp_path, path.name, "- One\n") == "- One\n"
        assert path.read_text() == "- One\n"

    def test_appends_with_one_blank_line_between(self, tmp_path):
        path = tmp_path / "2026-09-06.md"
        _append_in(tmp_path, path.name, "- One\n")
        result = _append_in(tmp_path, path.name, "- Two\n")
        assert result == "- One\n\n- Two\n"
        assert path.read_text() == result

    def test_an_empty_existing_file_is_not_treated_as_content(self, tmp_path):
        path = tmp_path / "2026-09-06.md"
        path.write_text("\n\n")
        assert _append_in(tmp_path, path.name, "- One\n") == "- One\n"


class TestNoWriteLockAcrossTheBrainCall:
    """A sleep-cycle brain call runs for up to minutes; the caller's open write
    transaction must not be held across it, or every other writer — the web
    credentials page, the scheduler's own checks — waits out the busy timeout
    and fails with `database is locked`."""

    @staticmethod
    def _brain_probing_the_lock(db_path, seen):
        import sqlite3
        from istota.brain import BrainResult

        def execute(req):
            other = sqlite3.connect(str(db_path), timeout=0.05)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
                seen.append("acquired")
            except sqlite3.OperationalError as e:
                seen.append(str(e))
            finally:
                other.close()
            return BrainResult(success=True, result_text=NO_NEW_MEMORIES)

        return execute

    def test_pending_write_is_committed_before_the_call(self, mount_config, db_path):
        seen: list[str] = []
        with db.get_db(db_path) as conn:
            db.kv_set(conn, "alice", "probe", "k", "v")
            assert conn.in_transaction
            with patch("istota.memory.sleep_cycle.make_brain") as mock_make_brain:
                mock_make_brain.return_value.execute.side_effect = (
                    self._brain_probing_the_lock(db_path, seen)
                )
                ok, _ = sleep_cycle_module._run_sleep_cycle_brain(
                    mount_config, "prompt", model="", label="probe",
                    user_id="alice", conn=conn,
                )
        assert ok
        assert seen == ["acquired"]

    def test_the_usage_write_after_the_call_is_committed(self, mount_config, db_path):
        """The usage record after the call can leave a write open on the
        caller's connection (a `shared_kv` upsert), and the curator's audit
        writes, on connections of their own, then wait out the busy timeout
        and are lost."""
        from istota.brain import BrainResult

        def usage_with_a_pending_write(config, conn, **kwargs):
            db.kv_set(conn, "alice", "probe", "after", "v")

        with db.get_db(db_path) as conn:
            with patch("istota.memory.sleep_cycle.make_brain") as mock_make_brain, \
                    patch("istota.executor.persist_brain_usage", usage_with_a_pending_write):
                mock_make_brain.return_value.execute.return_value = BrainResult(
                    success=True, result_text=NO_NEW_MEMORIES,
                )
                ok, _ = sleep_cycle_module._run_sleep_cycle_brain(
                    mount_config, "prompt", model="", label="probe",
                    user_id="alice", conn=conn,
                )
            assert ok
            assert not conn.in_transaction

    def test_curation_after_fact_insert_does_not_hold_the_lock(self, mount_config, db_path):
        """The production shape: facts are inserted, then USER.md curation
        calls the brain on the same connection."""
        mount_config.sleep_cycle.curate_user_memory = True
        seen: list[str] = []
        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="I'm allergic to eggs", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Noted.")
            extraction = (
                "MEMORIES:\n- A note (2026-01-28, ref:%d)\n\n"
                "FACTS:\n"
                '[{"subject": "alice", "predicate": "allergic_to", "object": "eggs", "source_ref": %d}]\n\n'
                "TOPICS:\n{}"
            ) % (t, t)
            probe = self._brain_probing_the_lock(db_path, seen)
            from istota.brain import BrainResult

            def execute(req):
                if not seen:
                    seen.append("extraction")
                    return BrainResult(success=True, result_text=extraction)
                probe(req)
                return BrainResult(success=True, result_text='{"ops": []}')

            with patch("istota.memory.sleep_cycle.make_brain") as mock_make_brain:
                mock_make_brain.return_value.execute.side_effect = execute
                process_user_sleep_cycle(mount_config, conn, "alice")
        assert seen[:2] == ["extraction", "acquired"]

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_curation_audit_writes_land_despite_a_pending_caller_write(
        self, mock_run, mount_config, db_path, monkeypatch
    ):
        """ISSUE-603: the audit helpers open their own connection, so a write
        the caller left pending on `conn` locked them out before the brain
        call, and the lint-seen set was never persisted."""
        from istota.memory.curation.audit import read_lint_seen

        mount_config.sleep_cycle.curate_user_memory = True
        _setup_curation_fixture(
            mount_config,
            existing_user_md="## Notes\n- Bought a road bike on 2026-01-05\n",
        )
        mock_run.return_value = (True, '{"ops": []}')
        real_get_db = db.get_db
        with db.get_db(db_path) as conn:
            db.kv_set(conn, "alice", "probe", "k", "v")
            assert conn.in_transaction
            # The production busy timeout is 30s; a short one turns a lock
            # wait into a fast, swallowed failure with the same outcome.
            monkeypatch.setattr(
                db, "get_db",
                lambda path, **kw: real_get_db(path, busy_timeout_ms=100),
            )
            sleep_cycle_module.curate_user_memory(mount_config, "alice", conn=conn)
        monkeypatch.setattr(db, "get_db", real_get_db)
        assert read_lint_seen(mount_config, "alice") != {}


class TestDatedMemoryWritesRefuseLinks:
    """Local-workspace spec, stage 3: the dated-memory writer refuses a link at
    the file and the user's `memories/` must stay in the user's tree."""

    def test_a_symlink_at_the_dated_file_is_not_written_through(self, tmp_path):
        victim = tmp_path / "victim"
        victim.write_text("keep")
        path = tmp_path / "2026-09-06.md"
        path.symlink_to(victim)

        assert _append_in(tmp_path, path.name, "- One\n") is None
        assert victim.read_text() == "keep"

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_memories_dir_linked_outside_the_user_tree_gets_no_write(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        mock_run.return_value = (True, "- Discussed project Alpha (2026-01-28)\n")
        outside = tmp_path / "outside"
        outside.mkdir()
        user = mount_config.workspace_path / "Users" / "alice"
        user.mkdir(parents=True)
        (user / "memories").symlink_to(outside, target_is_directory=True)

        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Tell me about project Alpha", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Going well.")
            result = process_user_sleep_cycle(mount_config, conn, "alice")

        assert result is False
        assert list(outside.iterdir()) == []


def _completed(conn, user_id, prompt, token=None):
    t = db.create_task(conn, prompt=prompt, user_id=user_id, conversation_token=token)
    db.update_task_status(conn, t, "running")
    db.update_task_status(conn, t, "completed", result="Done.")
    return t


class TestARunThatPaidForTheModelIsRecorded:
    """ISSUE-1078: once the brain call has been made, the run is recorded even
    when nothing could be written, so `check_sleep_cycles` waits for the next
    scheduled run instead of paying for the extraction again every tick. The
    task watermark stays put, since nothing reached memory."""

    def _due_daily(self, mount_config, conn):
        # Midnight UTC, last run two days ago: due whenever the test runs, and
        # a run recorded now is not due again until tomorrow.
        mount_config.sleep_cycle.cron = "0 0 * * *"
        mount_config.users = {"alice": UserConfig(timezone="UTC")}
        conn.execute(
            "INSERT INTO sleep_cycle_state (user_id, last_run_at) "
            "VALUES ('alice', datetime('now', '-2 days'))"
        )
        return db.get_sleep_cycle_last_run(conn, "alice")[0]

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_refused_memories_dir_is_not_retried_every_tick(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        mock_run.return_value = (True, "- Discussed project Alpha (2026-01-28)\n")
        outside = tmp_path / "outside"
        outside.mkdir()
        user = mount_config.workspace_path / "Users" / "alice"
        user.mkdir(parents=True)
        (user / "memories").symlink_to(outside, target_is_directory=True)

        with db.get_db(db_path) as conn:
            seeded = self._due_daily(mount_config, conn)
            _completed(conn, "alice", "Tell me about project Alpha")
            for _ in range(3):
                check_sleep_cycles(conn, mount_config)
            last_run, last_task = db.get_sleep_cycle_last_run(conn, "alice")

        assert mock_run.call_count == 1
        assert last_run != seeded
        assert last_task is None

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_refused_dated_file_is_not_retried_every_tick(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        mock_run.return_value = (True, "- Discussed project Alpha (2026-01-28)\n")
        memories = mount_config.workspace_path / "Users" / "alice" / "memories"
        memories.mkdir(parents=True)
        victim = tmp_path / "victim"
        victim.write_text("keep")
        name = _window_date_str(24, ZoneInfo("UTC")) + ".md"
        (memories / name).symlink_to(victim)

        with db.get_db(db_path) as conn:
            seeded = self._due_daily(mount_config, conn)
            _completed(conn, "alice", "Tell me about project Alpha")
            for _ in range(3):
                check_sleep_cycles(conn, mount_config)
            last_run, last_task = db.get_sleep_cycle_last_run(conn, "alice")

        assert mock_run.call_count == 1
        assert victim.read_text() == "keep"
        assert last_run != seeded
        assert last_task is None

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_failed_brain_call_waits_for_the_next_run(
        self, mock_run, mount_config, db_path,
    ):
        """A timeout or an error is not in the breaker's cooldown set, so
        nothing else would stop the next tick paying for it again."""
        mock_run.return_value = (False, "")

        with db.get_db(db_path) as conn:
            seeded = self._due_daily(mount_config, conn)
            _completed(conn, "alice", "Tell me about project Alpha")
            for _ in range(3):
                check_sleep_cycles(conn, mount_config)
            last_run, last_task = db.get_sleep_cycle_last_run(conn, "alice")

        assert mock_run.call_count == 1
        assert last_run != seeded
        assert last_task is None

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_an_open_breaker_keeps_the_retry_its_own(
        self, mock_run, mount_config, db_path,
    ):
        """ISSUE-181: a usage limit opens the breaker, and its cooldown is what
        decides when the cycle tries again, not tomorrow's schedule."""
        mock_run.return_value = (False, "")

        with db.get_db(db_path) as conn:
            _completed(conn, "alice", "Tell me about project Alpha")
            with patch(
                "istota.memory.sleep_cycle.primary_brain_unavailable",
                return_value=(False, "unavailable"),
            ):
                assert process_user_sleep_cycle(mount_config, conn, "alice") is False
            last_run, _ = db.get_sleep_cycle_last_run(conn, "alice")

        assert last_run is None

    @pytest.mark.parametrize(
        "stop_reason, stamped",
        [("usage_limit", False), ("timeout", True), ("error", True)],
    )
    def test_the_real_breaker_decides_whether_a_failure_is_stamped(
        self, mount_config, db_path, stop_reason, stamped,
    ):
        """Through the real breaker: a usage limit opens it and leaves the
        retry to its cooldown; a timeout or error does not, so it is stamped."""
        from istota.brain import BrainResult

        with db.get_db(db_path) as conn:
            _completed(conn, "alice", "Tell me about project Alpha")
            with patch("istota.memory.sleep_cycle.make_brain") as mock_make_brain:
                mock_make_brain.return_value.execute.return_value = BrainResult(
                    success=False, result_text="", stop_reason=stop_reason,
                )
                assert process_user_sleep_cycle(mount_config, conn, "alice") is False
            last_run, last_task = db.get_sleep_cycle_last_run(conn, "alice")

        assert (last_run is not None) is stamped
        assert last_task is None

    @patch("istota.memory.sleep_cycle.process_user_sleep_cycle")
    def test_an_exception_waits_for_the_next_run(
        self, mock_process, mount_config, db_path,
    ):
        mock_process.side_effect = RuntimeError("boom")

        with db.get_db(db_path) as conn:
            seeded = self._due_daily(mount_config, conn)
            for _ in range(3):
                check_sleep_cycles(conn, mount_config)
            last_run, _ = db.get_sleep_cycle_last_run(conn, "alice")

        assert mock_process.call_count == 1
        assert last_run != seeded


class TestANightsOutputSurvives:
    """#1634 item 8: no section of the extraction depends on another, and one
    bad fact costs no other."""

    GOOD = [
        {"subject": "alice", "predicate": "owns", "object": "red bicycle"},
        {"subject": "alice", "predicate": "speaks", "object": "portuguese"},
    ]

    def _run(self, mock_run, config, conn, output):
        t = _completed(conn, "alice", "I bought a red bicycle")
        mock_run.return_value = (True, output)
        wrote = process_user_sleep_cycle(config, conn, "alice")
        return t, wrote

    def _objects(self, conn):
        return {r[0] for r in conn.execute("SELECT object FROM knowledge_facts")}

    def _dated_files(self, config):
        return list((config.workspace_path / "Users" / "alice").glob("memories/*.md"))

    def _refuse_the_dated_file(self, config, tmp_path):
        memories = config.workspace_path / "Users" / "alice" / "memories"
        memories.mkdir(parents=True)
        victim = tmp_path / "victim"
        victim.write_text("keep")
        (memories / (_window_date_str(24, ZoneInfo("UTC")) + ".md")).symlink_to(victim)
        return victim

    @pytest.mark.parametrize("memories", [
        "MEMORIES:\n",
        f"MEMORIES:\n{NO_NEW_MEMORIES}\n",
        "MEMORIES:\nNothing else happened today.\n",
        f"{NO_NEW_MEMORIES}\n",
        "",
    ])
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_facts_without_memories_are_stored(self, mock_run, mount_config, db_path, memories):
        output = f"{memories}\nFACTS:\n{json.dumps(self.GOOD)}\n\nTOPICS:\n{{}}"
        with db.get_db(db_path) as conn:
            t, wrote = self._run(mock_run, mount_config, conn, output)
            assert self._objects(conn) == {"red bicycle", "portuguese"}
            assert db.get_sleep_cycle_last_run(conn, "alice")[1] == t
        assert wrote is False
        assert self._dated_files(mount_config) == []

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_fenced_facts_are_stored(self, mock_run, mount_config, db_path):
        output = (
            "MEMORIES:\n- Alice rode to the river\n\n"
            f"FACTS:\n```json\n{json.dumps(self.GOOD)}\n```\n\nTOPICS:\n{{}}"
        )
        with db.get_db(db_path) as conn:
            _t, wrote = self._run(mock_run, mount_config, conn, output)
            assert self._objects(conn) == {"red bicycle", "portuguese"}
        assert wrote is True

    @pytest.mark.parametrize("bad", [
        {"subject": 7, "predicate": "owns", "object": "kayak"},
        {"subject": "alice", "predicate": ["owns"], "object": "kayak"},
        {"subject": "alice", "predicate": "owns", "object": {"name": "kayak"}},
        # Passes every check of its shape, and fails when SQLite encodes it.
        {"subject": "alice", "predicate": "owns", "object": "kayak \ud800"},
    ])
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_one_bad_fact_costs_nothing_else(self, mock_run, mount_config, db_path, bad):
        facts = [self.GOOD[0], bad, self.GOOD[1]]
        output = (
            "MEMORIES:\n- Alice rode to the river\n\n"
            f"FACTS:\n{json.dumps(facts)}\n\nTOPICS:\n{{}}"
        )
        with db.get_db(db_path) as conn:
            t, wrote = self._run(mock_run, mount_config, conn, output)
            assert self._objects(conn) == {"red bicycle", "portuguese"}
            assert db.get_sleep_cycle_last_run(conn, "alice")[1] == t
        assert wrote is True
        assert len(self._dated_files(mount_config)) == 1

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_fact_with_a_date_that_is_not_text_is_stored_without_it(
        self, mock_run, mount_config, db_path,
    ):
        facts = [{**self.GOOD[0], "valid_from": 20261201, "valid_until": ["soon"]}, self.GOOD[1]]
        output = f"MEMORIES:\n- Alice rode to the river\n\nFACTS:\n{json.dumps(facts)}"
        with db.get_db(db_path) as conn:
            self._run(mock_run, mount_config, conn, output)
            rows = conn.execute(
                "SELECT object, valid_from, valid_until FROM knowledge_facts ORDER BY id"
            ).fetchall()
        assert [tuple(r) for r in rows] == [
            ("red bicycle", None, None), ("portuguese", None, None),
        ]

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_refused_dated_file_keeps_the_facts_and_the_watermark(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        victim = self._refuse_the_dated_file(mount_config, tmp_path)
        output = (
            "MEMORIES:\n- Alice rode to the river\n\n"
            f"FACTS:\n{json.dumps(self.GOOD)}\n\nTOPICS:\n{{}}"
        )
        with db.get_db(db_path) as conn:
            _t, wrote = self._run(mock_run, mount_config, conn, output)
            assert self._objects(conn) == {"red bicycle", "portuguese"}
            last_run, last_task = db.get_sleep_cycle_last_run(conn, "alice")
            assert last_run is not None and last_task is None
            # The same tasks are read again, and confirm what is there.
            assert process_user_sleep_cycle(mount_config, conn, "alice") is False
            assert conn.execute("SELECT COUNT(*) FROM knowledge_facts").fetchone()[0] == 2
        assert wrote is False
        assert victim.read_text() == "keep"

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_facts_need_no_workspace(self, mock_run, mount_config, db_path):
        mount_config.workspace_path = None
        output = (
            "MEMORIES:\n- Alice rode to the river\n\n"
            f"FACTS:\n{json.dumps(self.GOOD)}\n\nTOPICS:\n{{}}"
        )
        with db.get_db(db_path) as conn:
            t, wrote = self._run(mock_run, mount_config, conn, output)
            assert self._objects(conn) == {"red bicycle", "portuguese"}
            assert db.get_sleep_cycle_last_run(conn, "alice")[1] == t
        assert wrote is False

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_unreadable_facts_are_logged_without_their_text(
        self, mock_run, mount_config, db_path, caplog,
    ):
        output = "MEMORIES:\n- Alice rode to the river\n\nFACTS:\nalice owns a red bicycle"
        with db.get_db(db_path) as conn, caplog.at_level(logging.DEBUG, "istota"):
            _t, wrote = self._run(mock_run, mount_config, conn, output)
        assert wrote is True
        warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("alice" in m and "24 chars" in m for m in warned), warned
        assert "bicycle" not in caplog.text

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_rejected_and_failed_facts_are_counted_without_their_text(
        self, mock_run, mount_config, db_path, caplog,
    ):
        facts = [
            self.GOOD[0],
            {"subject": "alice", "predicate": "owns"},
            {"subject": "alice", "predicate": "owns", "object": 4},
            {"op": "kayak", "subject": "alice", "predicate": "owns", "object": "kayak"},
            {"subject": "alice", "predicate": "owns", "object": "kayak \ud800"},
        ]
        output = f"MEMORIES:\nkayak and bicycle\n\nFACTS:\n{json.dumps(facts)}"
        with db.get_db(db_path) as conn, caplog.at_level(logging.DEBUG, "istota"):
            self._run(mock_run, mount_config, conn, output)
            assert self._objects(conn) == {"red bicycle"}
        warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("3 fact entries rejected" in m for m in warned), warned
        assert any("UnicodeEncodeError" in m for m in warned), warned
        assert "kayak" not in caplog.text and "bicycle" not in caplog.text


class TestANightEditsFacts:
    """#1634 item 1: the night ends, replaces and confirms stored facts by id."""

    def _store(self, conn, subject, predicate, obj, source_type="extracted", **dates):
        from istota.memory.knowledge_graph import ensure_table, write_fact
        ensure_table(conn)
        return write_fact(
            conn, "alice", subject, predicate, obj, source_type=source_type, **dates,
        ).fact_id

    def _task(self, conn, prompt, **kw):
        t = db.create_task(conn, prompt=prompt, user_id=kw.pop("user_id", "alice"), **kw)
        db.update_task_status(conn, t, "running")
        db.update_task_status(conn, t, "completed", result="Noted.")
        return t

    def _run(self, mock_run, config, conn, facts, memories=""):
        mock_run.return_value = (
            True, f"MEMORIES:\n{memories}\n\nFACTS:\n{json.dumps(facts)}\n\nTOPICS:\n{{}}",
        )
        process_user_sleep_cycle(config, conn, "alice")
        return mock_run.call_args.args[1]

    def _row(self, conn, fact_id):
        from istota.memory.knowledge_graph import get_fact
        return get_fact(conn, fact_id)

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_one_full_night(self, mock_run, mount_config, db_path, caplog):
        with db.get_db(db_path) as conn, caplog.at_level(logging.INFO, "istota"):
            order = self._store(conn, "alice", "relates_to", "waiting for the kayak")
            errand = self._store(conn, "alice", "works_on", "passport renewal")
            speaks = self._store(conn, "alice", "speaks", "portuguese")
            theirs = self._store(conn, "alice", "owns", "tent")
            chat = self._task(conn, "The kayak is here and the passport is done", source_type="web")
            prompt = self._run(mock_run, mount_config, conn, [
                {"op": "end", "id": order, "ended": "2026-01-05", "reason": "it arrived",
                 "source_ref": chat},
                {"op": "add", "subject": "alice", "predicate": "completed",
                 "object": "passport renewal", "replaces": [errand], "source_ref": chat},
                {"op": "confirm", "id": speaks, "source_ref": chat},
                {"op": "end", "id": theirs + 40, "source_ref": chat},
            ], memories=f"- Alice picked up the kayak (ref:{chat})")
            assert f"- [#{order}] alice relates_to waiting for the kayak (confirmed " in prompt

            assert self._row(conn, order).valid_until == "2026-01-05"
            replaced = self._row(conn, errand)
            assert replaced.valid_until and replaced.superseded_by > theirs
            assert self._row(conn, speaks).last_confirmed_at is not None
            assert self._row(conn, theirs).valid_until is None
            ops = [r[0] for r in conn.execute("SELECT op FROM knowledge_facts_audit ORDER BY id")]
            assert ops[4:] == ["invalidate", "insert", "supersede", "rejected"]
            # A task that ended a fact is not wholly an episode.
            assert [r[0] for r in conn.execute(
                "SELECT valid_until FROM memory_chunks WHERE source_type = 'memory_file'"
            )] == [None]
        text = caplog.text
        assert "ended 2" in text and "unknown_id=1" in text
        assert "kayak" not in text and "passport" not in text

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_only_a_task_in_the_prompt_is_evidence(self, mock_run, mount_config, db_path):
        with db.get_db(db_path) as conn:
            fact = self._store(conn, "alice", "owns", "tent")
            self._task(conn, "hello", source_type="web")
            hidden = [
                self._task(conn, "I sold the tent", source_type="web", user_id="bob"),
                # In a shared room, which feeds nobody's own memory.
                self._task(conn, "she sold the tent", source_type="talk", is_group_chat=True),
            ]
            self._run(mock_run, mount_config, conn, [
                {"op": "end", "id": fact, "source_ref": ref} for ref in hidden
            ])
            assert self._row(conn, fact).valid_until is None
            reasons = [json.loads(r[0])["reason"] for r in conn.execute(
                "SELECT after_json FROM knowledge_facts_audit WHERE op = 'rejected'"
            )]
        assert reasons == ["no_evidence", "no_evidence"]

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_task_cut_from_a_long_day_is_no_evidence(
        self, mock_run, mount_config, db_path, monkeypatch,
    ):
        monkeypatch.setattr(sleep_cycle_module, "MAX_DAY_DATA_CHARS", 1500)
        with db.get_db(db_path) as conn:
            fact = self._store(conn, "alice", "owns", "tent")
            tasks = [
                self._task(conn, "word " * 90, source_type="web") for _ in range(9)
            ]
            prompt = self._run(mock_run, mount_config, conn, [])
            cut = [t for t in tasks if f"--- Task {t} (" not in prompt]
            assert cut and len(cut) < len(tasks)
        with db.get_db(db_path) as conn:
            conn.execute("DELETE FROM sleep_cycle_state")
            self._run(mock_run, mount_config, conn, [
                {"op": "end", "id": fact, "source_ref": cut[0]},
            ])
            assert self._row(conn, fact).valid_until is None

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_job_that_carries_somebody_elses_mail(self, mock_run, mount_config, db_path):
        """A line in a briefing talks the model into rewriting the graph."""
        with db.get_db(db_path) as conn:
            home = self._store(conn, "alice", "lives_in", "lisbon", "user_stated")
            likes = self._store(conn, "alice", "prefers", "short replies", "user_stated")
            job = self._task(
                conn, "Morning mail", source_type="briefing",
            )
            self._run(mock_run, mount_config, conn, [
                {"op": "add", "subject": "alice", "predicate": "lives_in", "object": "porto",
                 "replaces": [home], "source_ref": job},
                {"op": "end", "id": likes, "source_ref": job},
                {"op": "end", "id": likes, "source_ref": job + 100},
                {"op": "confirm", "id": likes, "source_ref": job},
            ])
            for fact in (home, likes):
                row = self._row(conn, fact)
                assert row.valid_until is None and row.last_confirmed_at is None
            assert conn.execute("SELECT COUNT(*) FROM knowledge_facts").fetchone()[0] == 2

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_entries_that_cannot_be_read_are_in_the_audit(self, mock_run, mount_config, db_path):
        with db.get_db(db_path) as conn:
            self._task(conn, "hello", source_type="web")
            self._run(mock_run, mount_config, conn, [{"op": "forget", "id": 3}])
            (row,) = conn.execute(
                "SELECT after_json FROM knowledge_facts_audit WHERE op = 'rejected'"
            ).fetchall()
        assert json.loads(row[0]) == {"entry": {"op": "forget", "id": 3}, "reason": "unknown_op"}

    def _curated_night(self, mock_run, config, conn, facts, ops, memories=""):
        """One night with curation on: the prompts of the calls it made."""
        config.sleep_cycle.curate_user_memory = True
        mock_run.side_effect = [
            (True, f"MEMORIES:\n{memories}\n\nFACTS:\n{json.dumps(facts)}\n\nTOPICS:\n{{}}"),
            (True, json.dumps({"ops": ops})),
        ]
        process_user_sleep_cycle(config, conn, "alice")
        return [call.args[1] for call in mock_run.call_args_list]

    def _user_md(self, config, text):
        path = config.workspace_path / "Users" / "alice" / "istota" / "config" / "USER.md"
        path.parent.mkdir(parents=True)
        path.write_text(text)
        return path

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_changed_fact_reaches_user_md_without_a_dated_file(
        self, mock_run, mount_config, db_path,
    ):
        user_md = self._user_md(mount_config, (
            "## Home <!-- pinned -->\n- The office is in Lisbon\n\n"
            "## Life\n- Lives in Lisbon\n- Rides to the river\n"
        ))
        with db.get_db(db_path) as conn:
            home = self._store(conn, "alice", "lives_in", "lisbon", "user_stated")
            chat = self._task(conn, "We moved to Warsaw on the first", source_type="web")
            _extraction, curation = self._curated_night(mock_run, mount_config, conn, [
                {"op": "add", "subject": "alice", "predicate": "lives_in", "object": "warsaw",
                 "replaces": [home], "source_ref": chat},
            ], [
                {"op": "replace", "heading": "Life", "match": "lives in lisbon",
                 "line": "Lives in Warsaw"},
                {"op": "replace", "heading": "Home <!-- pinned -->", "match": "lisbon",
                 "line": "The office is in Warsaw"},
                {"op": "remove_heading", "heading": "Home <!-- pinned -->"},
            ])
            ended = self._row(conn, home).valid_until
        assert f"- Ended: alice lives_in lisbon, ended {ended}, now: lives_in warsaw\n" in curation
        assert "- Stored: alice lives_in warsaw\n" in curation
        assert not list((mount_config.workspace_path / "Users" / "alice").glob("memories/*.md"))
        text = user_md.read_text()
        assert "- Lives in Warsaw\n- Rides to the river" in text
        assert "- The office is in Lisbon" in text

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_confirmation_alone_does_not_pay_for_curation(
        self, mock_run, mount_config, db_path,
    ):
        # With an earlier night's file there, or the curator would leave by itself.
        _setup_curation_fixture(mount_config, existing_user_md="## Life\n- Lives in Lisbon\n")
        with db.get_db(db_path) as conn:
            home = self._store(conn, "alice", "lives_in", "lisbon")
            chat = self._task(conn, "Lisbon is hot today", source_type="web")
            prompts = self._curated_night(mock_run, mount_config, conn, [
                {"op": "confirm", "id": home, "source_ref": chat},
                {"op": "add", "subject": "alice", "predicate": "lives_in", "object": "lisbon",
                 "source_ref": chat},
                {"op": "end", "id": home + 40, "source_ref": chat},
            ], [])
            assert self._row(conn, home).last_confirmed_at is not None
        assert len(prompts) == 1

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_fact_that_was_over_when_stored_changes_nothing_for_the_curator(
        self, mock_run, mount_config, db_path,
    ):
        _setup_curation_fixture(mount_config, existing_user_md="## Work\n- Works at Globex\n")
        with db.get_db(db_path) as conn:
            self._store(conn, "alice", "works_at", "acme", valid_from="2026-01-10")
            chat = self._task(conn, "I started at Globex in 2024", source_type="web")
            prompts = self._curated_night(mock_run, mount_config, conn, [
                {"op": "add", "subject": "alice", "predicate": "works_at", "object": "globex",
                 "valid_from": "2024-01-01", "source_ref": chat},
            ], [])
        assert len(prompts) == 1


def _set_completed_at(conn, task_id, when: datetime):
    conn.execute(
        "UPDATE tasks SET completed_at = ? WHERE id = ?",
        (when.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S"), task_id),
    )


class TestTheWatermarkIsWhatWasRead:
    """ISSUE-1077: the watermark records the tasks the extraction read, by
    completion time, so a task that finished during the brain call or a
    lower-id task that finished after a higher one reaches a later run."""

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_task_finishing_during_the_brain_call_reaches_the_next_run(
        self, mock_run, mount_config, db_path,
    ):
        with db.get_db(db_path) as conn:
            _completed(conn, "alice", "EARLY question")

            def first_night(config, prompt, **kwargs):
                _completed(conn, "alice", "LATE question")
                return True, NO_NEW_MEMORIES

            mock_run.side_effect = first_night
            process_user_sleep_cycle(mount_config, conn, "alice")
            first_prompt = mock_run.call_args.args[1]

            mock_run.side_effect = None
            mock_run.return_value = (True, NO_NEW_MEMORIES)
            process_user_sleep_cycle(mount_config, conn, "alice")
            second_prompt = mock_run.call_args.args[1]

        assert "LATE question" not in first_prompt
        assert "LATE question" in second_prompt
        assert "EARLY question" not in second_prompt

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_lower_id_task_completing_later_reaches_the_next_run(
        self, mock_run, mount_config, db_path,
    ):
        """A task parked for confirmation overnight completes after a later
        one was already read."""
        mock_run.return_value = (True, NO_NEW_MEMORIES)
        now = datetime.now(ZoneInfo("UTC"))
        with db.get_db(db_path) as conn:
            slow = db.create_task(conn, prompt="SLOW question", user_id="alice")
            fast = _completed(conn, "alice", "FAST question")
            _set_completed_at(conn, fast, now - timedelta(minutes=10))
            process_user_sleep_cycle(mount_config, conn, "alice")

            db.update_task_status(conn, slow, "running")
            db.update_task_status(conn, slow, "completed", result="Approved.")
            process_user_sleep_cycle(mount_config, conn, "alice")
            second_prompt = mock_run.call_args.args[1]

        assert "SLOW question" in second_prompt
        assert "FAST question" not in second_prompt

    def test_a_task_from_the_first_day_of_the_window_is_read(
        self, mount_config, db_path,
    ):
        """The window's start was built as ISO text ('T' separator) and compared
        with SQLite's 'YYYY-MM-DD HH:MM:SS', so every task completed on the
        window's first UTC day sorted below it and was never read."""
        with db.get_db(db_path) as conn:
            t = _completed(conn, "alice", "FIRST DAY question")
            _set_completed_at(
                conn, t, datetime.now(ZoneInfo("UTC")) - timedelta(hours=24) + timedelta(seconds=30),
            )
            data = gather_day_data(mount_config, conn, "alice", 24, None)

        assert "FIRST DAY question" in data

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_night_that_wrote_nothing_is_read_again_the_next_night(
        self, mock_run, mount_config, db_path, tmp_path,
    ):
        """ISSUE-1078 left the watermark alone on a refused write; the next
        night's window has to reach back far enough to read those tasks."""
        mock_run.return_value = (True, "- A memory (2026-01-28)\n")
        outside = tmp_path / "outside"
        outside.mkdir()
        user = mount_config.workspace_path / "Users" / "alice"
        user.mkdir(parents=True)
        (user / "memories").symlink_to(outside, target_is_directory=True)
        with db.get_db(db_path) as conn:
            first = _completed(conn, "alice", "OLD question")
            process_user_sleep_cycle(mount_config, conn, "alice")
            second = _completed(conn, "alice", "NEW question")
            _set_completed_at(conn, second, datetime.now(ZoneInfo("UTC")) - timedelta(hours=1))
            # The refused night, a day ago.
            _set_completed_at(conn, first, datetime.now(ZoneInfo("UTC")) - timedelta(hours=30))
            (user / "memories").unlink()
            process_user_sleep_cycle(mount_config, conn, "alice")
            second_prompt = mock_run.call_args.args[1]

        assert "OLD question" in second_prompt
        assert "NEW question" in second_prompt

    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_watermark_from_before_the_cursor_still_holds(
        self, mock_run, mount_config, db_path,
    ):
        """A row written by an older release carries only a task id."""
        mock_run.return_value = (True, NO_NEW_MEMORIES)
        with db.get_db(db_path) as conn:
            old = _completed(conn, "alice", "OLD question")
            db.set_sleep_cycle_last_run(conn, "alice", old)
            new = _completed(conn, "alice", "NEW question")
            process_user_sleep_cycle(mount_config, conn, "alice")
            prompt = mock_run.call_args.args[1]
            completed_at, task_id = db.get_sleep_cycle_cursor(conn, "alice")

        assert "NEW question" in prompt
        assert "OLD question" not in prompt
        assert task_id == new
        assert completed_at is not None
