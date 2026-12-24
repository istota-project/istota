"""The `writing` and `editing` skills: doc-only, safe in a shared room, the
first in every task's prompt and the second on the menu.

`writing` is how the bot writes; `editing` is how it changes somebody else's
text, and refers to the catalogue in `writing` by heading. Their prose is held
by `tests/test_prompt_style.py` and `writing`'s positional references by
`tests/test_prompt_split.py`.
"""

import re

import pytest

from istota.config import Config
from istota.skills._loader import load_skill_index, load_skills, select_skills
from tests.support.skills_show import BUNDLED_SKILLS, show_bundled_skill

SOURCE_TYPES = [
    "web", "talk", "email", "sms", "whatsapp", "cli", "repl", "scheduled",
    "subtask", "assignment", "heartbeat", "briefing",
]


def _bundled_index():
    return load_skill_index(BUNDLED_SKILLS, bundled_dir=BUNDLED_SKILLS)


def _body(name: str) -> str:
    text = (BUNDLED_SKILLS / name / "skill.md").read_text(encoding="utf-8")
    return text.removeprefix("---\n").partition("\n---\n")[2]


def _show(name, tmp_path, monkeypatch, capsys, **settings):
    config = Config(db_path=tmp_path / "istota.db", temp_dir=tmp_path / "tmp",
                    workspace_path=tmp_path, **settings)
    return show_bundled_skill(name, config, tmp_path=tmp_path,
                              monkeypatch=monkeypatch, capsys=capsys)


class TestTheIndexEntries:
    @pytest.mark.parametrize("name, always", [("writing", True), ("editing", False)])
    def test_doc_only_and_loaded_when_it_should_be(self, name, always):
        meta = _bundled_index()[name]
        assert meta.cli is False
        assert meta.always_include is always
        assert meta.admin_only is False
        assert meta.source_types == []

    @pytest.mark.parametrize("name", ["writing", "editing"])
    def test_safe_in_a_shared_room_and_local(self, name):
        meta = _bundled_index()[name]
        assert meta.shared_room == "safe"
        assert meta.egress == "local"

    def test_neither_brings_the_other(self):
        """`editing` would then load every time, or `writing` be printed twice."""
        index = _bundled_index()
        assert index["writing"].companion_skills == []
        assert index["editing"].companion_skills == []


class TestSelection:
    @pytest.mark.parametrize("source_type", SOURCE_TYPES)
    def test_writing_loads_once_and_editing_waits(self, source_type):
        selected = list(select_skills("", source_type, set(), _bundled_index()))
        assert selected.count("writing") == 1
        assert "editing" not in selected

    def test_an_edit_request_does_not_select_editing_by_its_words(self):
        """The bot chooses it from the menu; words in a message choose nothing."""
        selected = select_skills("proofread and tighten this", "talk", set(), _bundled_index())
        assert "editing" not in selected

    @pytest.mark.parametrize("source_type", ["talk", "briefing"])
    def test_a_disabled_writing_stays_out(self, source_type):
        selected = select_skills("", source_type, set(), _bundled_index(),
                                 disabled_skills={"writing"})
        assert "writing" not in selected

    def test_a_briefing_drops_the_persona_and_keeps_the_rules(self):
        index = _bundled_index()
        selected = list(select_skills("", "briefing", set(), index))
        assert any(index[name].exclude_persona for name in selected)
        assert index["writing"].exclude_persona is False
        docs = load_skills(BUNDLED_SKILLS, selected, "Istota", "istota",
                           skill_index=index, bundled_dir=BUNDLED_SKILLS)
        assert docs.count("## The catalogue") == 1


class TestSkillsShow:
    def test_the_editing_body_arrives_whole(self, tmp_path, monkeypatch, capsys):
        out = _show("editing", tmp_path, monkeypatch, capsys)
        assert "# Editing somebody else's text" in out
        assert "## What to return" in out
        assert '"status": "error"' not in out

    def test_the_writing_body_arrives_whole(self, tmp_path, monkeypatch, capsys):
        out = _show("writing", tmp_path, monkeypatch, capsys)
        assert "## The catalogue" in out
        assert "### Writing for the wrong reader" in out
        assert '"status": "error"' not in out

    @pytest.mark.parametrize("name, heading", [
        ("writing", "## The catalogue"), ("editing", "## What to return"),
    ])
    def test_a_disabled_skill_is_refused(self, name, heading, tmp_path, monkeypatch, capsys):
        out = _show(name, tmp_path, monkeypatch, capsys, disabled_skills=[name])
        assert heading not in out
        assert "disabled" in out


class TestTheTwoBodiesAgree:
    def test_writing_names_the_command_that_loads_editing(self):
        assert "istota-skill skills show editing" in _body("writing")

    def test_every_catalogue_heading_editing_names_exists(self):
        writing = _body("writing")
        catalogue = writing.partition("## The catalogue\n")[2]
        headings = set(re.findall(r"^### (.+)$", catalogue, re.MULTILINE))
        tells = _body("editing").partition("## Strong and weak tells\n")[2].partition("\n## ")[0]
        named = re.findall(r'"([^"]+)"', tells)
        assert len(named) >= 4
        assert set(named) <= headings
        assert "Forced triads" in catalogue
