"""The `writing` skill: a doc-only menu skill, safe in a shared room, eager on
briefing tasks as `briefing`'s companion, and what `skills show writing` hands
the model.

Its prose is held by `tests/test_prompt_style.py` (dashes, banned words, the
persona's list as a subset of its own, a word ceiling) and its positional
references by `tests/test_prompt_split.py`.
"""

from istota.config import Config
from istota.skills._loader import load_skill_index, select_skills
from tests.support.skills_show import BUNDLED_SKILLS, show_bundled_skill


def _bundled_index():
    return load_skill_index(BUNDLED_SKILLS, bundled_dir=BUNDLED_SKILLS)


class TestTheIndexEntry:
    def test_it_is_a_doc_only_menu_skill(self):
        meta = _bundled_index()["writing"]
        assert meta.cli is False
        assert meta.always_include is False
        assert meta.admin_only is False
        assert meta.source_types == []

    def test_it_is_safe_in_a_shared_room_and_local(self):
        meta = _bundled_index()["writing"]
        assert meta.shared_room == "safe"
        assert meta.egress == "local"


class TestSkillsShow:
    def test_the_body_arrives_whole(self, tmp_path, monkeypatch, capsys):
        config = Config(db_path=tmp_path / "istota.db", temp_dir=tmp_path / "tmp",
                        workspace_path=tmp_path)
        out = show_bundled_skill("writing", config, tmp_path=tmp_path,
                                 monkeypatch=monkeypatch, capsys=capsys)
        assert "# Writing and editing prose" in out
        assert "## The catalogue" in out
        assert "## What to return" in out
        assert '"status": "error"' not in out

    def test_a_disabled_skill_is_refused(self, tmp_path, monkeypatch, capsys):
        config = Config(db_path=tmp_path / "istota.db", temp_dir=tmp_path / "tmp",
                        workspace_path=tmp_path, disabled_skills=["writing"])
        out = show_bundled_skill("writing", config, tmp_path=tmp_path,
                                 monkeypatch=monkeypatch, capsys=capsys)
        assert "## The catalogue" not in out
        assert "disabled" in out


class TestTheBriefingCompanion:
    """Briefings drop the persona, and with it the writing section; the
    companion is how a briefing gets the rules."""

    def test_a_briefing_task_selects_writing_beside_briefing(self):
        index = _bundled_index()
        selected = select_skills("", "briefing", set(), index)
        assert "briefing" in selected
        assert "writing" in selected

    def test_a_disabled_writing_leaves_briefing_alone(self):
        index = _bundled_index()
        selected = select_skills("", "briefing", set(), index,
                                 disabled_skills={"writing"})
        assert "briefing" in selected
        assert "writing" not in selected

    def test_the_briefing_set_still_drops_the_persona(self):
        index = _bundled_index()
        selected = select_skills("", "briefing", set(), index)
        assert any(index[name].exclude_persona for name in selected)
        assert index["writing"].exclude_persona is False

    def test_an_ordinary_task_leaves_writing_in_the_menu(self):
        index = _bundled_index()
        assert "writing" not in select_skills("", "talk", set(), index)
