"""Tests for TASKS.md file polling and task creation."""

import sqlite3
from unittest.mock import patch

import pytest

from tests.support.mail_sends import capture_sends

from istota.config import Config, EmailConfig, UserConfig
from istota.db import Task, init_db
from istota.tasks_file_poller import (
    TASKS_FILE_PATTERN,
    compute_content_hash,
    discover_tasks_files,
    handle_tasks_file_completion,
    normalize_task_content,
    parse_tasks_file,
    poll_user_tasks_file,
    update_task_in_file,
)


# --- Fixtures ---


@pytest.fixture
def db_path(tmp_path):
    """Create and initialize a temporary SQLite database."""
    path = tmp_path / "test.db"
    init_db(path)
    return path


@pytest.fixture
def make_config(tmp_path, db_path):
    """Factory for creating Config with temp paths and optional overrides."""
    def _make(**overrides):
        defaults = dict(
            db_path=db_path,
            workspace_path=tmp_path / "mount",
            users={"alice": UserConfig(display_name="Alice", email_addresses=["alice@example.com"])},
            email=EmailConfig(enabled=False),
        )
        defaults.update(overrides)
        return Config(**defaults)
    return _make


# --- TestNormalizeTaskContent ---


class TestNormalizeTaskContent:
    def test_basic_normalization(self):
        assert normalize_task_content("  Hello  World  ") == "hello world"

    def test_strip_timestamp_prefix(self):
        assert normalize_task_content("2025-01-26 12:34 | Send email") == "send email"

    def test_strip_result_suffix(self):
        assert normalize_task_content("Send email | Result: Email sent successfully") == "send email"

    def test_strip_error_suffix(self):
        assert normalize_task_content("Send email | Error: SMTP timeout") == "send email"

    def test_strip_trailing_ellipsis(self):
        assert normalize_task_content("Checking calendar...") == "checking calendar"

    def test_strip_all_combined(self):
        result = normalize_task_content("2025-01-26 12:34 | Send email... | Result: done")
        assert result == "send email"

    def test_empty_string(self):
        assert normalize_task_content("") == ""


# --- TestComputeContentHash ---


class TestComputeContentHash:
    def test_deterministic(self):
        h1 = compute_content_hash("Send email to Bob")
        h2 = compute_content_hash("Send email to Bob")
        assert h1 == h2

    def test_length_12(self):
        h = compute_content_hash("Some task")
        assert len(h) == 12

    def test_normalized_before_hash(self):
        # Different surface forms that normalize to same content should produce same hash
        h1 = compute_content_hash("Send email")
        h2 = compute_content_hash("2025-01-26 12:34 | Send email | Result: done")
        assert h1 == h2

    def test_different_content_different_hash(self):
        h1 = compute_content_hash("Send email")
        h2 = compute_content_hash("Read calendar")
        assert h1 != h2


# --- TestParseTasksFile ---


class TestParseTasksFile:
    def test_pending_task(self):
        content = "- [ ] Send email to Bob"
        tasks = parse_tasks_file(content)
        assert len(tasks) == 1
        assert tasks[0].status == "pending"
        assert tasks[0].normalized_content == "send email to bob"

    def test_in_progress_task(self):
        content = "- [~] Checking calendar..."
        tasks = parse_tasks_file(content)
        assert len(tasks) == 1
        assert tasks[0].status == "in_progress"

    def test_completed_task(self):
        content = "- [x] 2025-01-26 12:34 | Send email | Result: Email sent"
        tasks = parse_tasks_file(content)
        assert len(tasks) == 1
        assert tasks[0].status == "completed"

    def test_failed_task(self):
        content = "- [!] 2025-01-26 12:35 | Send email | Error: timeout"
        tasks = parse_tasks_file(content)
        assert len(tasks) == 1
        assert tasks[0].status == "failed"

    def test_multiple_tasks(self):
        content = """# Tasks

- [ ] First task
- [~] Second task...
- [x] 2025-01-26 12:34 | Third task | Result: Done
- [!] 2025-01-26 12:35 | Fourth task | Error: failed
"""
        tasks = parse_tasks_file(content)
        assert len(tasks) == 4
        assert tasks[0].status == "pending"
        assert tasks[1].status == "in_progress"
        assert tasks[2].status == "completed"
        assert tasks[3].status == "failed"

    def test_empty_content(self):
        assert parse_tasks_file("") == []

    def test_unknown_marker_skipped(self):
        content = "- [?] Unknown status task"
        tasks = parse_tasks_file(content)
        assert len(tasks) == 0

    def test_no_task_lines(self):
        content = """# Tasks

This is just a description.
No tasks here.
"""
        tasks = parse_tasks_file(content)
        assert len(tasks) == 0


# --- TestUpdateTaskInFile ---


class TestUpdateTaskInFile:
    def test_mark_in_progress(self):
        content = "- [ ] Send email to Bob"
        task_hash = compute_content_hash("Send email to Bob")
        result = update_task_in_file(content, task_hash, "in_progress")
        assert "- [~] Send email to Bob..." in result
        assert "- [ ]" not in result

    def test_mark_completed(self):
        content = "- [~] Send email to Bob..."
        task_hash = compute_content_hash("Send email to Bob")
        result = update_task_in_file(content, task_hash, "completed")
        assert "- [x]" in result
        assert "| Send email to Bob" in result
        assert "- [~]" not in result

    def test_mark_completed_with_result(self):
        content = "- [~] Send email to Bob..."
        task_hash = compute_content_hash("Send email to Bob")
        result = update_task_in_file(content, task_hash, "completed", result_summary="Email sent")
        assert "| Result: Email sent" in result

    def test_mark_failed(self):
        content = "- [~] Send email to Bob..."
        task_hash = compute_content_hash("Send email to Bob")
        result = update_task_in_file(content, task_hash, "failed")
        assert "- [!]" in result
        assert "| Send email to Bob" in result

    def test_mark_failed_with_error(self):
        content = "- [~] Send email to Bob..."
        task_hash = compute_content_hash("Send email to Bob")
        result = update_task_in_file(content, task_hash, "failed", error_message="SMTP timeout")
        assert "| Error: SMTP timeout" in result

    def test_preserves_other_lines(self):
        content = """# Tasks

- [ ] Task to update
- [ ] Other task
- [x] 2025-01-26 12:34 | Done task | Result: ok

Some footer text"""
        task_hash = compute_content_hash("Task to update")
        result = update_task_in_file(content, task_hash, "in_progress")
        assert "- [~] Task to update..." in result
        assert "- [ ] Other task" in result
        assert "- [x]" in result
        assert "Some footer text" in result


# --- TestPollUserTasksFile ---


class TestPollUserTasksFile:
    @patch("istota.tasks_file_poller._write_tasks_file")
    @patch("istota.tasks_file_poller._read_tasks_file")
    def test_creates_tasks_for_pending(self, mock_read, mock_write, make_config):
        config = make_config()
        mock_read.return_value = "- [ ] Send email\n- [ ] Read calendar"
        mock_write.return_value = None

        task_ids = poll_user_tasks_file(config, "alice", "/Users/alice/istota/config/TASKS.md")

        assert len(task_ids) == 2
        # Verify tasks exist in DB
        conn = sqlite3.connect(config.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM tasks WHERE source_type = 'istota_file'").fetchall()
        assert len(rows) == 2
        conn.close()
        # Verify write was called to update file with in-progress markers
        mock_write.assert_called_once()

    @patch("istota.tasks_file_poller._write_tasks_file")
    @patch("istota.tasks_file_poller._read_tasks_file")
    def test_skips_tracked_tasks(self, mock_read, mock_write, make_config):
        config = make_config()
        mock_read.return_value = "- [ ] Send email"

        # First poll creates the task
        task_ids_1 = poll_user_tasks_file(config, "alice", "/Users/alice/istota/config/TASKS.md")
        assert len(task_ids_1) == 1

        # Second poll should skip (already tracked)
        task_ids_2 = poll_user_tasks_file(config, "alice", "/Users/alice/istota/config/TASKS.md")
        assert len(task_ids_2) == 0

    @patch("istota.tasks_file_poller._write_tasks_file")
    @patch("istota.tasks_file_poller._read_tasks_file")
    def test_skips_non_pending(self, mock_read, mock_write, make_config):
        config = make_config()
        mock_read.return_value = "- [~] In progress...\n- [x] 2025-01-26 12:34 | Done | Result: ok"

        task_ids = poll_user_tasks_file(config, "alice", "/Users/alice/istota/config/TASKS.md")
        assert len(task_ids) == 0
        mock_write.assert_not_called()

    @patch("istota.tasks_file_poller._read_tasks_file")
    def test_handles_read_error(self, mock_read, make_config):
        config = make_config()
        mock_read.side_effect = OSError("File not found")

        task_ids = poll_user_tasks_file(config, "alice", "/Users/alice/istota/config/TASKS.md")
        assert task_ids == []

    @patch("istota.tasks_file_poller._write_tasks_file")
    @patch("istota.tasks_file_poller._read_tasks_file")
    def test_updates_file_with_in_progress(self, mock_read, mock_write, make_config):
        config = make_config()
        mock_read.return_value = "- [ ] Send email"

        poll_user_tasks_file(config, "alice", "/Users/alice/istota/config/TASKS.md")

        mock_write.assert_called_once()
        written_content = mock_write.call_args[0][2]  # positional arg: config, path, content
        assert "- [~] Send email..." in written_content
        assert "- [ ]" not in written_content


class TestTheTextKeepsItsCase:
    """The hash ignores case and extra spaces; the task the bot gets does not (#1352)."""

    PATH = "/Users/alice/istota/config/TASKS.md"
    LINE = '- [ ] Read https://example.com/Docs/AbC123 and save "Q3  Report.PDF"'
    TEXT = 'Read https://example.com/Docs/AbC123 and save "Q3  Report.PDF"'

    @pytest.fixture
    def polled(self, tmp_path, make_config, db_path):
        from istota import db

        f = tmp_path / "mount/Users/alice/istota/config/TASKS.md"
        f.parent.mkdir(parents=True)
        f.write_text(self.LINE + "\n")
        config = make_config()
        [task_id] = poll_user_tasks_file(config, "alice", self.PATH)
        with db.get_db(db_path) as conn:
            return config, db.get_task(conn, task_id)

    def test_the_prompt_is_the_line_as_typed(self, polled):
        assert polled[1].prompt == self.TEXT

    def test_the_hash_of_a_recorded_line_does_not_change(self):
        # Another value here would run every line already recorded again.
        [task] = parse_tasks_file(self.LINE)
        assert task.content_hash == "e7410265569f"
        assert parse_tasks_file(self.LINE.lower())[0].content_hash == task.content_hash

    def test_a_line_separator_in_the_text_does_not_cost_the_mail(self, tmp_path, make_config):
        # Pasted text can hold one; as typed it is refused in a header.
        from istota import db
        from istota.skills.email import build_message

        f = tmp_path / "mount/Users/alice/istota/config/TASKS.md"
        f.parent.mkdir(parents=True)
        f.write_text("- [ ] Read\u2028This\n", encoding="utf-8")
        config = make_config()
        [task_id] = poll_user_tasks_file(config, "alice", self.PATH)
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
        config.email = EmailConfig(enabled=True, bot_email="istota@example.com")
        with capture_sends() as sends:
            handle_tasks_file_completion(config, task, success=True, result="Done")
        build_message(sends.mail, from_addr="istota@example.com", domain="example.com")
        assert sends.mail.subject.endswith(": Read This")

    def test_the_mail_subject_and_the_cli_list_show_it_as_typed(
        self, polled, capsys, monkeypatch,
    ):
        from argparse import Namespace

        from istota import cli

        config, task = polled
        config.email = EmailConfig(enabled=True, bot_email="istota@example.com")
        with capture_sends() as sends:
            handle_tasks_file_completion(config, task, success=True, result="Done")
        assert self.TEXT[:50] in sends.mail.subject

        monkeypatch.setattr(cli, "load_config", lambda *_a, **_k: config)
        cli.cmd_tasks_file_status(Namespace(config=None, user=None, limit=5))
        assert self.TEXT[:40] in capsys.readouterr().out


class TestATaskIsOneLine:
    """An empty checkbox, which an editor leaves after Enter at the end of a
    checklist item, matches nothing and takes nothing from the next line (#1173)."""

    PATH = "/Users/alice/istota/config/TASKS.md"

    @pytest.fixture
    def tasks_file(self, tmp_path, make_config):
        f = tmp_path / "mount/Users/alice/istota/config/TASKS.md"
        f.parent.mkdir(parents=True)
        return make_config(), f

    def _prompts(self, db_path):
        with sqlite3.connect(db_path) as conn:
            return [r[0] for r in conn.execute("SELECT prompt FROM tasks")]

    def test_an_empty_checkbox_does_not_swallow_a_finished_line(
        self, tasks_file, db_path,
    ):
        config, f = tasks_file
        f.write_text(
            "- [ ] \n- [x] 2026-12-01 09:00 | Email bob the invoice | Result: sent\n")
        assert poll_user_tasks_file(config, "alice", self.PATH) == []
        assert self._prompts(db_path) == []

    def test_an_empty_checkbox_does_not_hide_the_next_task(self, tasks_file, db_path):
        config, f = tasks_file
        f.write_text("- [ ] \n- [ ] Email bob the invoice\n")
        poll_user_tasks_file(config, "alice", self.PATH)
        assert self._prompts(db_path) == ["Email bob the invoice"]
        assert f.read_text() == "- [ ] \n- [~] Email bob the invoice...\n"

    def test_an_empty_checkbox_at_the_end_is_no_task(self, tasks_file, db_path):
        config, f = tasks_file
        f.write_text("- [ ] Email bob the invoice\n- [ ] ")
        poll_user_tasks_file(config, "alice", self.PATH)
        assert self._prompts(db_path) == ["Email bob the invoice"]

    def test_a_match_never_spans_lines(self):
        content = "intro\n\n  - [ ] indented\n-\n[ ] split\n- [\n] split too\n"
        tasks = parse_tasks_file(content)
        assert [t.original_line for t in tasks] == ["  - [ ] indented"]

    def test_a_no_break_space_still_separates(self):
        content = "- [ ] first\n - [ ] second\n- [ ] \r\n"
        tasks = parse_tasks_file(content)
        assert [t.normalized_content for t in tasks] == ["first", "second"]

    def test_text_that_normalizes_to_nothing_is_no_task(self):
        assert parse_tasks_file("- [ ] ...\n- [ ] | Result: x\n") == []

    def test_a_line_the_old_pattern_already_ran_is_not_run_again(
        self, tasks_file, db_path,
    ):
        # Before the fix the empty checkbox ran this line under the hash of
        # `- [ ] Email bob the invoice` and never marked it.
        from istota import db
        config, f = tasks_file
        with db.get_db(db_path) as conn:
            task_id = db.create_task(
                conn, prompt="- [ ] email bob the invoice", user_id="alice",
                source_type="istota_file")
            db.track_istota_file_task(
                conn, user_id="alice",
                content_hash=compute_content_hash("- [ ] Email bob the invoice"),
                original_line="- [ ] \n- [ ] Email bob the invoice",
                normalized_content="- [ ] email bob the invoice",
                file_path=self.PATH, task_id=task_id)
        f.write_text("- [ ] \n- [ ] Email bob the invoice\n")
        assert poll_user_tasks_file(config, "alice", self.PATH) == []
        assert self._prompts(db_path) == ["- [ ] email bob the invoice"]


class TestALineAddedAgainRunsAgain:
    """A pending line whose earlier task finished is a new request (#1174)."""

    PATH = "/Users/alice/istota/config/TASKS.md"

    @pytest.fixture
    def tasks_file(self, tmp_path, make_config):
        f = tmp_path / "mount/Users/alice/istota/config/TASKS.md"
        f.parent.mkdir(parents=True)
        return make_config(), f

    def _run_once(self, config, f, *, success=True):
        from istota import db
        f.write_text("- [ ] Check the backups\n")
        (task_id,) = poll_user_tasks_file(config, "alice", self.PATH)
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
        handle_tasks_file_completion(config, task, success, "all good")
        return task_id

    @pytest.mark.parametrize("success", [True, False])
    def test_a_line_added_again_after_it_ran_runs_again(self, tasks_file, success):
        config, f = tasks_file
        self._run_once(config, f, success=success)
        finished = f.read_text().splitlines()[0]
        assert finished.startswith("- [x] " if success else "- [!] ")

        f.write_text(f.read_text() + "- [ ] Check the backups\n")
        assert len(poll_user_tasks_file(config, "alice", self.PATH)) == 1
        # The earlier line is history and keeps its own result.
        assert f.read_text() == f"{finished}\n- [~] Check the backups...\n"

    def test_a_line_unticked_runs_again(self, tasks_file):
        config, f = tasks_file
        self._run_once(config, f)
        f.write_text("- [ ] Check the backups\n")
        assert len(poll_user_tasks_file(config, "alice", self.PATH)) == 1
        assert f.read_text() == "- [~] Check the backups...\n"

    def test_the_second_run_is_written_back_to_its_own_line(self, tasks_file):
        from istota import db
        config, f = tasks_file
        self._run_once(config, f)
        finished = f.read_text().splitlines()[0]
        f.write_text(f.read_text() + "- [ ] Check the backups\n")
        (second,) = poll_user_tasks_file(config, "alice", self.PATH)
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, second)
        handle_tasks_file_completion(config, task, True, "still good")
        first_line, second_line = f.read_text().splitlines()
        assert first_line == finished
        assert second_line.endswith("| Check the backups | Result: still good")

    def test_a_line_whose_task_was_cancelled_runs_again(self, tasks_file, db_path):
        # A cancelled task posts nothing, so its row never leaves `pending`.
        config, f = tasks_file
        f.write_text("- [ ] Check the backups\n")
        (task_id,) = poll_user_tasks_file(config, "alice", self.PATH)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE id = ?", (task_id,))
        f.write_text("- [ ] Check the backups\n")
        assert len(poll_user_tasks_file(config, "alice", self.PATH)) == 1

    def test_a_line_whose_task_the_scheduler_failed_runs_again(
        self, tasks_file, db_path,
    ):
        # The reapers fail a stuck task in SQL and deliver nothing, so the
        # row stays `pending`.
        config, f = tasks_file
        f.write_text("- [ ] Check the backups\n")
        (task_id,) = poll_user_tasks_file(config, "alice", self.PATH)
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE tasks SET status = 'failed' WHERE id = ?", (task_id,))
        f.write_text("- [ ] Check the backups\n")
        assert len(poll_user_tasks_file(config, "alice", self.PATH)) == 1

    def test_a_lost_in_progress_marker_is_written_again(self, tasks_file):
        # Both of a run's writes failing must not read as the line added again.
        from istota import db
        from istota import tasks_file_poller as poller
        config, f = tasks_file
        f.write_text("- [ ] Email bob the invoice\n")
        with patch.object(poller, "_write_tasks_file", side_effect=OSError("mount")), \
                patch.object(poller, "_poll_again") as poll_again:
            (task_id,) = poll_user_tasks_file(config, "alice", self.PATH)
        poll_again.assert_called_once_with(config, "alice")
        assert f.read_text() == "- [ ] Email bob the invoice\n"

        assert poll_user_tasks_file(config, "alice", self.PATH) == []
        assert f.read_text() == "- [~] Email bob the invoice...\n"

        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
        with patch.object(poller, "_write_tasks_file", side_effect=OSError("mount")):
            handle_tasks_file_completion(config, task, True, "sent")
        assert poll_user_tasks_file(config, "alice", self.PATH) == []
        assert f.read_text().startswith("- [x] ")

    def test_a_line_whose_task_is_still_queued_is_not_queued_twice(
        self, tasks_file,
    ):
        # The poll's `[~]` write-back failed, so the line is still open.
        config, f = tasks_file
        f.write_text("- [ ] Check the backups\n")
        assert len(poll_user_tasks_file(config, "alice", self.PATH)) == 1
        f.write_text("- [ ] Check the backups\n")
        assert poll_user_tasks_file(config, "alice", self.PATH) == []

    def test_a_stale_marker_and_a_re_added_line_each_get_their_own(
        self, tasks_file, db_path,
    ):
        # The first run's completion write was lost (ISSUE-726), and the line
        # was added again before the next poll.
        config, f = tasks_file
        f.write_text("- [ ] Check the backups\n")
        (task_id,) = poll_user_tasks_file(config, "alice", self.PATH)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE istota_file_tasks SET status = 'completed',"
                " result_summary = 'all good', completed_at = '2026-01-02 03:04:05'"
                " WHERE task_id = ?", (task_id,))
        f.write_text(f.read_text() + "- [ ] Check the backups\n")
        assert len(poll_user_tasks_file(config, "alice", self.PATH)) == 1
        assert f.read_text() == (
            "- [x] 2026-01-02 03:04 | Check the backups | Result: all good\n"
            "- [~] Check the backups...\n")


# --- TestHandleTasksFileCompletion ---


class TestHandleTasksFileCompletion:
    def _setup_task_and_istota_entry(self, config):
        """Create a task and its corresponding istota_file_tasks entry."""
        conn = sqlite3.connect(config.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row

        # Create the main task
        cursor = conn.execute(
            """INSERT INTO tasks (prompt, user_id, source_type, status)
               VALUES (?, ?, ?, ?) RETURNING id""",
            ("send email", "alice", "istota_file", "running"),
        )
        task_id = cursor.fetchone()[0]

        # Create istota_file_tasks entry
        conn.execute(
            """INSERT INTO istota_file_tasks
               (user_id, content_hash, original_line, normalized_content,
                file_path, task_id, status)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("alice", compute_content_hash("Send email"),
             "- [~] Send email...", "send email",
             "/Users/alice/istota/config/TASKS.md", task_id, "pending"),
        )
        conn.commit()

        task = Task(
            id=task_id, status="running", source_type="istota_file",
            user_id="alice", prompt="send email",
        )
        conn.close()
        return task

    @patch("istota.tasks_file_poller._write_tasks_file")
    @patch("istota.tasks_file_poller._read_tasks_file")
    def test_success_updates_file_and_db(self, mock_read, mock_write, make_config):
        config = make_config()
        task = self._setup_task_and_istota_entry(config)
        mock_read.return_value = "- [~] Send email..."

        handle_tasks_file_completion(config, task, success=True, result="Email sent successfully")

        # Verify file was updated
        mock_write.assert_called_once()
        written = mock_write.call_args[0][2]
        assert "- [x]" in written
        assert "Send email" in written

        # Verify DB status updated
        conn = sqlite3.connect(config.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, result_summary FROM istota_file_tasks WHERE task_id = ?",
            (task.id,),
        ).fetchone()
        assert row["status"] == "completed"
        assert row["result_summary"] == "Email sent successfully"
        conn.close()

    @patch("istota.tasks_file_poller._write_tasks_file")
    @patch("istota.tasks_file_poller._read_tasks_file")
    def test_failure_updates_file_and_db(self, mock_read, mock_write, make_config):
        config = make_config()
        task = self._setup_task_and_istota_entry(config)
        mock_read.return_value = "- [~] Send email..."

        handle_tasks_file_completion(config, task, success=False, result="SMTP timeout")

        mock_write.assert_called_once()
        written = mock_write.call_args[0][2]
        assert "- [!]" in written

        conn = sqlite3.connect(config.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, error_message FROM istota_file_tasks WHERE task_id = ?",
            (task.id,),
        ).fetchone()
        assert row["status"] == "failed"
        assert row["error_message"] == "SMTP timeout"
        conn.close()

    @patch("istota.tasks_file_poller._write_tasks_file")
    @patch("istota.tasks_file_poller._read_tasks_file")
    def test_sends_email_notification(self, mock_read, mock_write, make_config):
        config = make_config(
            email=EmailConfig(enabled=True, bot_email="istota@example.com",
                              smtp_host="smtp.example.com", smtp_port=587,
                              imap_host="imap.example.com",
                              imap_user="istota", imap_password="pass"),
        )
        task = self._setup_task_and_istota_entry(config)
        mock_read.return_value = "- [~] Send email..."

        with capture_sends() as sends:
            handle_tasks_file_completion(config, task, success=True, result="Done")

        assert sends.mail.to == ("alice@example.com",)
        assert "Task Completed" in sends.mail.subject
        assert sends.sender.from_addr == "istota@example.com"

    @patch("istota.tasks_file_poller._write_tasks_file")
    @patch("istota.tasks_file_poller._read_tasks_file")
    def test_skips_email_when_not_configured(self, mock_read, mock_write, make_config):
        config = make_config(email=EmailConfig(enabled=False))
        task = self._setup_task_and_istota_entry(config)
        mock_read.return_value = "- [~] Send email..."

        with capture_sends() as sends:
            handle_tasks_file_completion(config, task, success=True, result="Done")
        assert len(sends) == 0

    @patch("istota.tasks_file_poller._write_tasks_file")
    @patch("istota.tasks_file_poller._read_tasks_file")
    def test_no_istota_task_found(self, mock_read, mock_write, make_config):
        config = make_config()
        # Task with no corresponding istota_file_tasks entry
        task = Task(
            id=9999, status="running", source_type="istota_file",
            user_id="alice", prompt="orphan task",
        )
        # Should return without error
        handle_tasks_file_completion(config, task, success=True, result="Done")
        mock_read.assert_not_called()
        mock_write.assert_not_called()


# --- TestDiscoverTasksFiles ---


class TestDiscoverTasksFiles:
    @patch("istota.tasks_file_poller.list_files")
    def test_discovers_tasks_md(self, mock_list_files, make_config):
        config = make_config()
        mock_list_files.return_value = [
            {"name": "TASKS.md", "is_dir": False},
            {"name": "notes.txt", "is_dir": False},
        ]
        discovered = discover_tasks_files(config)
        assert len(discovered) == 1
        assert discovered[0].owner_id == "alice"
        assert discovered[0].file_path == "/Users/alice/istota/config/TASKS.md"
        # Verify it scans istota/config/ not user root
        mock_list_files.assert_called_once_with(config, "/Users/alice/istota/config")

    @patch("istota.tasks_file_poller.list_files")
    def test_skips_directories(self, mock_list_files, make_config):
        config = make_config()
        mock_list_files.return_value = [
            {"name": "TASKS.md", "is_dir": True},
        ]
        discovered = discover_tasks_files(config)
        assert len(discovered) == 0

    @patch("istota.tasks_file_poller.list_files")
    def test_handles_missing_user_dir(self, mock_list_files, make_config):
        config = make_config()
        mock_list_files.side_effect = FileNotFoundError("No user directory")
        discovered = discover_tasks_files(config)
        assert len(discovered) == 0


# --- TestTasksFilePattern ---


class TestTasksFilePattern:
    def test_matches_tasks_md(self):
        assert TASKS_FILE_PATTERN.match("TASKS.md")

    def test_matches_case_insensitive(self):
        assert TASKS_FILE_PATTERN.match("tasks.md")
        assert TASKS_FILE_PATTERN.match("Tasks.md")

    def test_no_match_other_files(self):
        assert not TASKS_FILE_PATTERN.match("README.md")
        assert not TASKS_FILE_PATTERN.match("notes.txt")
        assert not TASKS_FILE_PATTERN.match("TASKS.txt")
        assert not TASKS_FILE_PATTERN.match("ISTOTA.md")
        assert not TASKS_FILE_PATTERN.match("_TASKS.md")


# --- TestTasksFileIsNotFollowed (ISSUE-596) ---


class TestTasksFileIsNotFollowed:
    """The poller reads and writes TASKS.md in the daemon, so no symlink, no FIFO."""

    def _config_dir(self, tmp_path):
        d = tmp_path / "mount/Users/alice/istota/config"
        d.mkdir(parents=True)
        return d

    def test_a_symlinked_tasks_file_creates_nothing_and_is_not_written(
        self, tmp_path, make_config, db_path,
    ):
        config = make_config()
        bob = tmp_path / "mount/Users/bob/istota/config/TASKS.md"
        bob.parent.mkdir(parents=True)
        bob.write_text("- [ ] SECRET bob item\n")
        (self._config_dir(tmp_path) / "TASKS.md").symlink_to(bob)

        created = poll_user_tasks_file(
            config, "alice", "/Users/alice/istota/config/TASKS.md")

        assert created == []
        assert bob.read_text() == "- [ ] SECRET bob item\n"
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0

    def test_a_fifo_does_not_block_the_poll(self, tmp_path, make_config):
        import os
        config = make_config()
        os.mkfifo(self._config_dir(tmp_path) / "TASKS.md")
        assert poll_user_tasks_file(
            config, "alice", "/Users/alice/istota/config/TASKS.md") == []

    def test_a_plain_tasks_file_still_round_trips(self, tmp_path, make_config):
        config = make_config()
        f = self._config_dir(tmp_path) / "TASKS.md"
        f.write_text("- [ ] real item\n")
        created = poll_user_tasks_file(
            config, "alice", "/Users/alice/istota/config/TASKS.md")
        assert len(created) == 1
        assert f.read_text().startswith("- [~]")

    def test_a_path_outside_the_users_config_dir_is_refused(
        self, tmp_path, make_config,
    ):
        config = make_config()
        bob = tmp_path / "mount/Users/bob/istota/config/TASKS.md"
        bob.parent.mkdir(parents=True)
        bob.write_text("- [ ] bob item\n")
        assert poll_user_tasks_file(
            config, "alice", "/Users/bob/istota/config/TASKS.md") == []
        assert bob.read_text() == "- [ ] bob item\n"


# --- TestFinishedMarkerReconcile (ISSUE-726) ---


def _host_zone(monkeypatch, name):
    import time
    with monkeypatch.context() as m:
        m.setenv("TZ", name)
        time.tzset()
        yield
    time.tzset()


@pytest.fixture
def utc_host(monkeypatch):
    """The host's clock in UTC, as the stack's daemon has it (#1178)."""
    yield from _host_zone(monkeypatch, "UTC")


@pytest.fixture
def tokyo_host(monkeypatch):
    """A host clock that is not UTC, so a UTC stamp cannot be the host's."""
    yield from _host_zone(monkeypatch, "Asia/Tokyo")


class TestTheCompletionMarkerIsInTheUsersZone:
    """A marker's stamp is the user's wall clock, not the server's (#1178)."""

    PATH = "/Users/alice/istota/config/TASKS.md"

    @pytest.mark.parametrize("success, marker", [(True, "x"), (False, "!")])
    def test_the_stamp_is_in_the_users_zone(
        self, tmp_path, make_config, db_path, utc_host, success, marker,
    ):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from istota.db import get_db, get_task

        config = make_config(users={"alice": UserConfig(timezone="Asia/Tokyo")})
        f = tmp_path / "mount/Users/alice/istota/config/TASKS.md"
        f.parent.mkdir(parents=True)
        f.write_text("- [ ] Check the backups\n")
        (task_id,) = poll_user_tasks_file(config, "alice", self.PATH)
        with get_db(db_path) as conn:
            task = get_task(conn, task_id)

        tokyo = ZoneInfo("Asia/Tokyo")
        before = datetime.now(tokyo).strftime("%Y-%m-%d %H:%M")
        handle_tasks_file_completion(config, task, success, "ok")
        after = datetime.now(tokyo).strftime("%Y-%m-%d %H:%M")

        text = f.read_text()
        assert text.startswith((f"- [{marker}] {before} |", f"- [{marker}] {after} |")), text

    def _profile_zone(self, db_path, zone):
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO user_profiles (user_id, timezone) VALUES ('alice', ?)", (zone,))

    def test_the_profile_row_names_the_zone(
        self, tmp_path, make_config, db_path, utc_host,
    ):
        config, f, _ = TestFinishedMarkerReconcile()._finished(
            tmp_path, make_config, db_path, completed_at="2026-01-02 03:04:05")
        self._profile_zone(db_path, "Asia/Tokyo")
        poll_user_tasks_file(config, "alice", self.PATH)
        assert f.read_text() == "- [x] 2026-01-02 12:04 | first | Result: done\n"

    def test_a_zone_name_zoneinfo_cannot_open_stamps_utc(
        self, tmp_path, make_config, db_path, tokyo_host,
    ):
        # `ZoneInfo("America")` raises IsADirectoryError, not ZoneInfoNotFoundError.
        self._profile_zone(db_path, "America")
        config, f, _ = TestFinishedMarkerReconcile()._finished(
            tmp_path, make_config, db_path, completed_at="2026-01-02 03:04:05")
        assert f.read_text() == "- [~] first...\n"
        poll_user_tasks_file(config, "alice", self.PATH)
        assert f.read_text() == "- [x] 2026-01-02 03:04 | first | Result: done\n"


class TestFinishedMarkerReconcile:
    """The poll writes a finished task's marker that its completion could not."""

    PATH = "/Users/alice/istota/config/TASKS.md"

    def _finished(self, tmp_path, make_config, db_path, *, completed_at):
        config = make_config()
        f = tmp_path / "mount/Users/alice/istota/config/TASKS.md"
        f.parent.mkdir(parents=True)
        f.write_text("- [ ] first\n")
        (task_id,) = poll_user_tasks_file(config, "alice", self.PATH)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE istota_file_tasks SET status = 'completed',"
                " result_summary = 'done', completed_at = ? WHERE task_id = ?",
                (completed_at, task_id),
            )
        return config, f, task_id

    def test_the_marker_carries_the_time_the_task_finished(
        self, tmp_path, make_config, db_path, tokyo_host,
    ):
        config, f, _ = self._finished(
            tmp_path, make_config, db_path, completed_at="2026-01-02 03:04:05")
        poll_user_tasks_file(config, "alice", self.PATH)

        # alice chose no zone, so her clock is UTC whatever the host's is.
        assert f.read_text() == "- [x] 2026-01-02 03:04 | first | Result: done\n"

    def test_the_reconciled_marker_is_in_the_users_zone(
        self, tmp_path, make_config, db_path, utc_host,
    ):
        config, f, _ = self._finished(
            tmp_path, make_config, db_path, completed_at="2026-01-02 03:04:05")
        config.users["alice"].timezone = "America/Los_Angeles"
        poll_user_tasks_file(config, "alice", self.PATH)
        assert f.read_text() == "- [x] 2026-01-01 19:04 | first | Result: done\n"

    def test_a_task_gone_from_tasks_leaves_a_hand_typed_marker_alone(
        self, tmp_path, make_config, db_path,
    ):
        config, f, task_id = self._finished(
            tmp_path, make_config, db_path, completed_at="2026-01-02 03:04:05")
        with sqlite3.connect(db_path) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        poll_user_tasks_file(config, "alice", self.PATH)
        assert f.read_text() == "- [~] first...\n"

    def test_a_row_from_another_file_is_not_applied(
        self, tmp_path, make_config, db_path,
    ):
        config, f, task_id = self._finished(
            tmp_path, make_config, db_path, completed_at="2026-01-02 03:04:05")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE istota_file_tasks SET file_path = ? WHERE task_id = ?",
                ("/Users/alice/istota/config/tasks.md", task_id),
            )
        poll_user_tasks_file(config, "alice", self.PATH)
        assert f.read_text() == "- [~] first...\n"


# --- the tree watcher gates the poll (#939) ---


class TestTheTreeWatcherGatesThePoll:
    """With the watcher answering, a user's config/ is listed only after it
    changed in Nextcloud, or after a completion's write failed."""

    @pytest.fixture
    def watched(self, make_config, tmp_path, monkeypatch):
        from istota.config import NextcloudConfig
        from istota.nextcloud import tree_watch

        from .support import tree_watch_fake

        config = make_config(
            nextcloud=NextcloudConfig(url="https://cloud.example.com", username="istota",
                                      app_password="x"),
            workspace_mount_path=tmp_path / "mount",
            users={"alice": UserConfig(display_name="Alice"), "bob": UserConfig()},
        )
        fake = tree_watch_fake.install(monkeypatch, users=("alice", "bob"), bot_dir="istota")
        tree_watch.run_pass(config)
        yield config, fake
        tree_watch.reset()

    def _listed(self, config):
        from istota.tasks_file_poller import poll_all_tasks_files

        with patch("istota.tasks_file_poller.list_files",
                   return_value=[{"name": "TASKS.md", "is_dir": False}]) as mock_list, \
             patch("istota.tasks_file_poller.poll_user_tasks_file", return_value=[]):
            poll_all_tasks_files(config)
        return [c.args[1] for c in mock_list.call_args_list]

    def test_only_a_changed_config_dir_is_listed(self, watched):
        from istota.nextcloud import tree_watch

        config, fake = watched
        assert len(self._listed(config)) == 2
        assert self._listed(config) == []

        fake.write("/Users/alice/istota/config/TASKS.md")
        tree_watch.run_pass(config)
        assert self._listed(config) == ["/Users/alice/istota/config"]

    def test_a_failed_completion_write_brings_the_next_poll(self, watched):
        config, _fake = watched
        self._listed(config)
        task = TestHandleTasksFileCompletion()._setup_task_and_istota_entry(config)
        with patch("istota.tasks_file_poller._read_tasks_file",
                   return_value="- [~] Send email..."), \
             patch("istota.tasks_file_poller._write_tasks_file", side_effect=OSError("mount")):
            handle_tasks_file_completion(config, task, success=True, result="Done")

        assert self._listed(config) == ["/Users/alice/istota/config"]

    def test_a_read_that_failed_is_tried_again_on_the_next_poll(self, watched):
        """Review finding: nothing changes in Nextcloud for a failed read, so
        the poll itself asks for the retry the old 30 s interval gave."""
        config, _fake = watched
        self._listed(config)
        with patch("istota.tasks_file_poller._tasks_file_lock", side_effect=OSError("mount")):
            poll_user_tasks_file(config, "alice", "/Users/alice/istota/config/TASKS.md")
        assert self._listed(config) == ["/Users/alice/istota/config"]

    def test_without_the_watcher_every_poll_lists(self, make_config):
        config = make_config()
        assert self._listed(config) == ["/Users/alice/istota/config"]
        assert self._listed(config) == ["/Users/alice/istota/config"]
