"""`istota-skill sensitive_actions ask`: the declared approval ask.

The verb writes a marker into the task's deferred directory and nothing else.
The daemon reads it after the attempt and parks the task on it; that half is
`tests/test_scheduler.py::TestDeclaredAsk`.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from istota import db
from istota.rooms import scopes as room_scopes
from istota.scheduler_deferred import (
    _KNOWN_DEFERRED_SUFFIXES,
    _purge_deferred_files_for_retry,
    _warn_unconsumed_deferred_files,
)
from istota.skills._loader import load_skill_index
from istota.skills.sensitive_actions import MAX_ACTION_CHARS, main

NO_OPERATOR_SKILLS = Path("/nonexistent-ops-skills-dir")
TASK_ID = 42


@pytest.fixture
def deferred_dir(tmp_path, monkeypatch):
    directory = tmp_path / "deferred"
    directory.mkdir()
    monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(directory))
    monkeypatch.setenv("ISTOTA_TASK_ID", str(TASK_ID))
    return directory


def _marker(directory: Path) -> Path:
    return directory / f"task_{TASK_ID}_confirmation_ask.json"


def _run(capsys, *argv) -> tuple[int, dict]:
    with pytest.raises(SystemExit) as exc:
        main(["ask", *argv])
    code = exc.value.code or 0
    return code, json.loads(capsys.readouterr().out)


def _run_ok(capsys, *argv) -> dict:
    # A success exits through `run_skill_main`, not `main`, so `main` returns.
    main(["ask", *argv])
    return json.loads(capsys.readouterr().out)


class TestRecording:
    def test_an_ask_is_recorded_in_the_tasks_marker(self, deferred_dir, capsys):
        out = _run_ok(capsys, "Delete x")
        assert out["status"] == "recorded"
        assert "Do not take the action" in out["next"]
        assert json.loads(_marker(deferred_dir).read_text()) == [{"action": "Delete x"}]

    def test_an_extra_says_so_in_the_marker(self, deferred_dir, capsys):
        out = _run_ok(capsys, "--extra", "File both as issues")
        assert out["status"] == "recorded"
        assert json.loads(_marker(deferred_dir).read_text()) == [
            {"action": "File both as issues", "extra": True},
        ]

    def test_a_second_ask_appends(self, deferred_dir, capsys):
        _run_ok(capsys, "Delete x")
        _run_ok(capsys, "Delete y")
        assert json.loads(_marker(deferred_dir).read_text()) == [
            {"action": "Delete x"}, {"action": "Delete y"},
        ]

    def test_whitespace_runs_collapse_to_one_line(self, deferred_dir, capsys):
        _run_ok(capsys, "  Delete the\n\nfive   files\tin Projects/  \n")
        assert json.loads(_marker(deferred_dir).read_text()) == [
            {"action": "Delete the five files in Projects/"},
        ]

    def test_exactly_the_limit_is_recorded(self, deferred_dir, capsys):
        action = "x" * MAX_ACTION_CHARS
        assert _run_ok(capsys, action)["status"] == "recorded"
        assert json.loads(_marker(deferred_dir).read_text()) == [{"action": action}]

    def test_a_marker_it_cannot_write_is_an_error(self, deferred_dir, capsys):
        # A directory where the file should be: the write cannot land.
        _marker(deferred_dir).mkdir()
        code, out = _run(capsys, "Delete x")
        assert code == 1
        assert out["status"] == "error"
        assert out["error"] == "could not record the ask"


class TestRefusals:
    @pytest.mark.parametrize("action", ["", "   ", "\n\t \n"])
    def test_an_empty_action_is_refused(self, deferred_dir, capsys, action):
        code, out = _run(capsys, action)
        assert code == 1
        assert out["status"] == "error"
        assert out["reason"] == "empty_action"
        assert not _marker(deferred_dir).exists()

    def test_one_character_over_the_limit_is_refused(self, deferred_dir, capsys):
        code, out = _run(capsys, "x" * (MAX_ACTION_CHARS + 1))
        assert code == 1
        assert out["reason"] == "action_too_long"
        assert not _marker(deferred_dir).exists()

    def test_the_limit_is_five_hundred(self):
        assert MAX_ACTION_CHARS == 500


class TestOutsideATask:
    def test_no_task_is_not_recorded_and_not_an_error(self, tmp_path, monkeypatch, capsys):
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)
        monkeypatch.delenv("ISTOTA_TASK_ID", raising=False)
        out = _run_ok(capsys, "Delete x")
        assert out == {
            "status": "not_recorded", "reason": "no_task",
            "next": "Ask the user in your answer.",
        }

    @pytest.mark.parametrize("missing", ["ISTOTA_DEFERRED_DIR", "ISTOTA_TASK_ID"])
    def test_either_variable_missing_records_nothing(
        self, deferred_dir, monkeypatch, capsys, missing,
    ):
        monkeypatch.delenv(missing)
        out = _run_ok(capsys, "Delete x")
        assert out["status"] == "not_recorded"
        assert list(deferred_dir.iterdir()) == []

    def test_a_task_id_that_is_not_a_number_records_nothing(
        self, deferred_dir, monkeypatch, capsys,
    ):
        # The id is spliced into a filename; `../x` must not name another file.
        monkeypatch.setenv("ISTOTA_TASK_ID", "../x")
        out = _run_ok(capsys, "Delete x")
        assert out["status"] == "not_recorded"
        assert list(deferred_dir.iterdir()) == []
        assert list(deferred_dir.parent.glob("*confirmation_ask*")) == []


class TestTheManifest:
    def test_the_skill_has_a_cli_and_keeps_its_reach(self):
        meta = load_skill_index(NO_OPERATOR_SKILLS)["sensitive_actions"]
        assert meta.cli is True
        assert meta.always_include is True
        assert meta.shared_room == "safe"
        assert meta.egress == "local"


class TestTheDeferredName:
    """The marker is a known deferred file: purged on retry, never reported."""

    def _task(self, tmp_path):
        path = tmp_path / "istota.db"
        db.init_db(path)
        with db.get_db(path) as conn:
            task_id = db.create_task(conn, prompt="p", user_id="alice", source_type="web")
            return db.get_task(conn, task_id)

    def test_the_suffix_is_known(self):
        assert "confirmation_ask" in _KNOWN_DEFERRED_SUFFIXES

    def test_the_retry_purge_clears_what_the_verb_wrote(
        self, tmp_path, monkeypatch, capsys,
    ):
        task = self._task(tmp_path)
        directory = tmp_path / "deferred"
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(directory))
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task.id))
        _run_ok(capsys, "Delete x")
        written = directory / f"task_{task.id}_confirmation_ask.json"
        assert written.exists()

        _purge_deferred_files_for_retry(task, directory)
        assert not written.exists()

    def test_a_left_over_marker_is_not_reported_as_unknown(
        self, tmp_path, monkeypatch, capsys, caplog,
    ):
        task = self._task(tmp_path)
        directory = tmp_path / "deferred"
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(directory))
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task.id))
        _run_ok(capsys, "Delete x")
        with caplog.at_level(logging.WARNING, logger="istota.scheduler"):
            _warn_unconsumed_deferred_files(task, directory)
        assert "confirmation_ask" not in caplog.text


class TestReachableWhereATaskCanPark:
    """The verb can only add a park, so every turn kind that parks may run it.

    Guest, correspondent, weak-surface, a job's mail posture and an unknown
    descendant all withhold scopes, and a `safe` skill is never one. A limited
    job withholds `external` skills, and this one is `local`. A public job keeps
    its room, so it can park, and keeps this skill by name. Research has no room
    and cannot park, so it keeps the narrower set.
    """

    def test_it_is_never_a_scope(self):
        index = load_skill_index(NO_OPERATOR_SKILLS)
        assert "sensitive_actions" not in room_scopes.all_scopes(index)

    def test_an_incognito_room_keeps_it(self):
        assert "sensitive_actions" not in room_scopes.INCOGNITO_DISABLED_SKILLS

    def test_a_public_job_keeps_it(self):
        assert "sensitive_actions" in room_scopes.PUBLIC_JOB_KEPT_SKILLS

    def test_research_does_not(self):
        assert "sensitive_actions" not in room_scopes.PUBLIC_KEPT_SKILLS
