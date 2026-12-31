"""`## Known facts` in an assembled prompt, from the stored rows (#1634).

`tests/test_knowledge_graph.py` covers which facts are chosen and how a line
reads. This is the seam: the request, the recalled passages, the memory cap and
the task's own command list all reach the block, and none of it leaves the
user half.
"""

import logging
from datetime import date, timedelta

import pytest

from istota import db
from istota.config import Config, MemorySearchConfig, SecurityConfig, UserConfig
from istota.executor import PROMPT_USER_LABEL, execute_task
from istota.memory.knowledge_graph import add_fact, ensure_table
from istota.memory.search import index_file

TODAY = date.today().isoformat()
MOVED = (date.today() - timedelta(days=20)).isoformat()
PLANNED = (date.today() + timedelta(days=60)).isoformat()


@pytest.fixture
def config(tmp_path):
    (tmp_path / "config" / "skills").mkdir(parents=True)
    (tmp_path / "temp").mkdir()
    db.init_db(tmp_path / "test.db")
    config = Config(
        db_path=tmp_path / "test.db",
        skills_dir=tmp_path / "config" / "skills",
        temp_dir=tmp_path / "temp",
        users={"alice": UserConfig()},
        security=SecurityConfig(skill_proxy_enabled=False, sandbox_enabled=False),
        memory_search=MemorySearchConfig(enabled=True, auto_recall=True),
        max_knowledge_facts=2,
    )
    with db.get_db(config.db_path) as conn:
        ensure_table(conn)
        for subject, predicate, obj, start in (
            ("alice", "lives_in", "lisbon", None),
            ("alice", "lives_in", "warsaw", MOVED),
            ("alice", "speaks", "polish", None),
            ("alice", "visiting", "turin", PLANNED),
            ("clara marsh", "owns", "canoe", None),
            ("clara marsh", "owns", "the old canoe trailer", None),
            ("dana", "owns", "tent", None),
        ):
            add_fact(conn, "alice", subject, predicate, obj, valid_from=start)
    return config


def _halves(config, request):
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, db.create_task(
            conn, prompt=request, user_id="alice", source_type="cli",
        ))
        ok, rendered, _actions, _trace = execute_task(task, config, [], conn=conn, dry_run=True)
    assert ok, rendered
    system, user = rendered.split(f"\n\n{PROMPT_USER_LABEL}\n", 1)
    return system, user


def _section(user):
    assert user.count("## Known facts\n") == 1
    return user.split("## Known facts\n\n", 1)[1].split("\n\n## ", 1)[0]


def test_the_section_from_the_rows_to_the_prompt(config):
    system, user = _halves(config, "Is there room for the canoe on the train from Lisbon?")
    assert _section(user) == (
        "What the user says now comes first, then the most recently confirmed fact, then "
        "recalled passages. If the user contradicts a fact below, correct it by its id. "
        "2 stored facts are not shown here; `istota-skill memory_search facts` lists them.\n"
        "\n"
        f"- [#2] alice lives_in warsaw (since {MOVED}, confirmed {TODAY})\n"
        f"- [#3] alice speaks polish (confirmed {TODAY})\n"
        f"- [#4] alice visiting turin (from {PLANNED}, confirmed {TODAY}) [temporary]\n"
        f"- [#6] clara marsh owns the old canoe trailer (confirmed {TODAY})\n"
        "\n"
        "No longer true, whatever an older passage says:\n"
        f"- alice lives_in lisbon, ended {MOVED}, now: lives_in warsaw"
    )
    assert user.index("## Known facts") < user.index("## User's request")
    for text in ("canoe", "polish", "turin", "most recently confirmed fact"):
        assert text not in system


def test_a_recalled_passage_about_the_old_home_is_put_right(config):
    """The request names neither home, and the passage alone would mislead."""
    with db.get_db(config.db_path) as conn:
        index_file(conn, "alice", "/memories/2026-01-05.md",
                   "- Alice walks along the river near the flat in Lisbon", "memory_file",
                   created_at="2026-01-05")
    _system, user = _halves(config, "the river near the flat")
    recalled = user.split("## Recalled memories", 1)[1]
    assert "- [memory_file, 2026-01-05] - Alice walks along the river near the flat in Lisbon" in recalled
    assert "- alice lives_in lisbon, ended" in _section(user)


def test_the_memory_cap_takes_the_ended_facts_first(config):
    request = "Is there room for the canoe on the train from Lisbon?"
    whole = _section(_halves(config, request)[1])
    config.max_memory_chars = len(whole) - 60
    section = _section(_halves(config, request)[1])
    assert "alice lives_in warsaw" in section and "canoe trailer" in section
    assert "ended" not in section and section.endswith("...[truncated]")


def test_no_command_is_named_that_the_task_does_not_have(config):
    config.disabled_skills = ["memory_search"]
    section = _section(_halves(config, "ok")[1])
    assert "alice lives_in warsaw" in section and "3 stored facts are not shown here." in section
    assert "istota-skill" not in section and "correct it" not in section


def test_a_failure_costs_the_section_and_not_the_task(config, monkeypatch, caplog):
    def broken(*_args, **_kwargs):
        raise RuntimeError("alice lives_in warsaw")

    monkeypatch.setattr("istota.memory.knowledge_graph.get_current_facts", broken)
    with caplog.at_level(logging.DEBUG, "istota"):
        _system, user = _halves(config, "Is there room for the canoe?")
    assert "## Known facts" not in user
    assert "Known facts not loaded" in caplog.text and "RuntimeError" in caplog.text
    assert "warsaw" not in caplog.text
