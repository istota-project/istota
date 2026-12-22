"""Tests for istota.skills._loader."""

import json
import os
import re
import shutil
from pathlib import Path

import pytest

from istota.skills._loader import (
    OVERLAY_LABEL,
    OVERLAY_MAX_BYTES,
    OVERLAY_READ_CAP_BYTES,
    OVERLAY_WARN_BYTES,
    _get_attachment_extensions,
    _parse_frontmatter,
    compute_skills_fingerprint,
    eligible_skill_names,
    expand_companions,
    advertised_cli_skills,
    format_cli_skills,
    get_skill_availability,
    inspect_overlay,
    load_skill_index,
    load_skills,
    load_skills_changelog,
    select_skills,
)
from istota.skills._types import SkillMeta


def _write_index(skills_dir: Path, content: str) -> Path:
    """Helper to write _index.toml in a skills directory."""
    skills_dir.mkdir(parents=True, exist_ok=True)
    index = skills_dir / "_index.toml"
    index.write_text(content)
    return skills_dir


def _write_skill(skills_dir: Path, name: str, content: str) -> Path:
    """Helper to write a skill .md file."""
    skills_dir.mkdir(parents=True, exist_ok=True)
    p = skills_dir / f"{name}.md"
    p.write_text(content)
    return p


def _write_skill_md(base_dir: Path, name: str, frontmatter: dict, body: str = "") -> Path:
    """Helper to write a skill.md with YAML frontmatter in a skill directory."""
    skill_dir = base_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    lines = ["---"]
    for key, value in frontmatter.items():
        if isinstance(value, bool):
            lines.append(f"{key}: {'true' if value else 'false'}")
        elif isinstance(value, list):
            if value and isinstance(value[0], dict):
                lines.append(f"{key}: {json.dumps(value, separators=(',', ':'))}")
            else:
                lines.append(f"{key}: [{', '.join(str(v) for v in value)}]")
        else:
            lines.append(f"{key}: {value}")
    lines.append("---")
    if body:
        lines.append(body)
    md_path = skill_dir / "skill.md"
    md_path.write_text("\n".join(lines) + "\n")
    return skill_dir


def _shallow_headings(text: str) -> list[str]:
    """Lines that render as a level-1 or level-2 heading.

    Every form CommonMark accepts, since the point of the demotion is that none
    of them survives out of an overlay: up to three leading spaces, and a space,
    a tab or the end of the line after the hashes.
    """
    return [
        ln for ln in text.split("\n")
        if re.match(r"^ {0,3}#{1,2}([ \t]|$)", ln)
    ]


def _empty_bundled(tmp_path: Path) -> Path:
    """Create an empty bundled dir so real bundled skills don't interfere."""
    d = tmp_path / "bundled"
    d.mkdir(parents=True, exist_ok=True)
    return d


class TestLoadSkillIndex:
    def test_load_index_parses_skills(self, tmp_path):
        skills_dir = _write_index(tmp_path / "skills", (
            '[files]\n'
            'description = "Nextcloud file operations"\n'
            'always_include = true\n'
            '\n'
            '[calendar]\n'
            'description = "CalDAV operations"\n'
            'resource_types = ["calendar"]\n'
            '\n'
            '[email]\n'
            'description = "Email formatting"\n'
            'keywords = ["email", "mail"]\n'
        ))
        index = load_skill_index(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert len(index) == 3
        assert index["files"].name == "files"
        assert index["files"].description == "Nextcloud file operations"
        assert index["files"].always_include is True
        assert index["calendar"].resource_types == ["calendar"]
        assert index["email"].keywords == ["email", "mail"]

    def test_load_index_defaults(self, tmp_path):
        skills_dir = _write_index(tmp_path / "skills", (
            '[minimal]\n'
            'description = "Bare skill"\n'
        ))
        index = load_skill_index(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        meta = index["minimal"]
        assert meta.always_include is False
        assert meta.keywords == []
        assert meta.resource_types == []
        assert meta.source_types == []

    def test_load_index_missing_file(self, tmp_path):
        index = load_skill_index(tmp_path / "nonexistent", bundled_dir=_empty_bundled(tmp_path))
        assert index == {}

    def test_load_index_empty_file(self, tmp_path):
        skills_dir = _write_index(tmp_path / "skills", "")
        index = load_skill_index(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert index == {}


class TestSelectSkills:
    def _make_index(self) -> dict[str, SkillMeta]:
        return {
            "files": SkillMeta(
                name="files",
                description="File ops",
                always_include=True,
            ),
            "calendar": SkillMeta(
                name="calendar",
                description="CalDAV",
                keywords=["calendar", "event", "meeting"],
                resource_types=["calendar"],
            ),
            "markets": SkillMeta(
                name="markets",
                description="Market data",
                source_types=["briefing"],
            ),
            "email": SkillMeta(
                name="email",
                description="Email",
                keywords=["email", "mail", "send"],
            ),
            "schedules": SkillMeta(
                name="schedules",
                description="Scheduled jobs",
                keywords=["schedule", "recurring", "cron"],
            ),
            "nextcloud": SkillMeta(
                name="nextcloud",
                description="Nextcloud OCS API",
                keywords=["share", "sharing", "shared", "public link", "unshare", "nextcloud", "permission", "access"],
            ),
        }

    def test_always_include(self):
        index = self._make_index()
        result = select_skills("hello", "talk", set(), index)
        assert "files" in result

    def test_pass1_logs_per_skill_reasons(self, caplog):
        """Pass 1 emits an INFO log of skill -> reason for observability."""
        import logging
        index = self._make_index()
        with caplog.at_level(logging.INFO, logger="istota.skills_loader"):
            select_skills(
                "send an email", "briefing", {"calendar"}, index,
            )
        msgs = [r.message for r in caplog.records if "pass1_selection" in r.message]
        assert len(msgs) == 1
        msg = msgs[0]
        # files: always_include
        assert "files(always_include)" in msg
        # markets: matched briefing source_type
        assert "markets(source_type=briefing)" in msg
        # Keyword matching no longer selects (single-axis model): no keyword=
        # reasons appear, and the keyword-only skills (email, calendar) are absent.
        assert "keyword=" not in msg
        assert "email(" not in msg
        assert "calendar(" not in msg

    def test_source_type_match(self):
        index = self._make_index()
        result = select_skills("generate briefing", "briefing", set(), index)
        assert "markets" in result

    def test_resource_type_alone_not_enough(self):
        """Resource type without keyword match should NOT select skill."""
        index = self._make_index()
        result = select_skills("what is next", "talk", {"calendar"}, index)
        assert "calendar" not in result

    def test_keyword_no_longer_selects_even_with_resource(self):
        """Single-axis model: keyword + resource match no longer selects."""
        index = self._make_index()
        result = select_skills("check my calendar", "talk", {"calendar"}, index)
        assert "calendar" not in result

    def test_keyword_without_resource_type_no_match(self):
        """Keyword match but missing required resource should NOT select skill."""
        index = self._make_index()
        result = select_skills("check my calendar", "talk", set(), index)
        assert "calendar" not in result

    def test_keyword_no_longer_selects(self):
        """A keyword-only skill is NOT eager-selected (single-axis model)."""
        index = self._make_index()
        result = select_skills("send an email to bob", "talk", set(), index)
        assert "email" not in result

    def test_keyword_no_longer_selects_case_insensitive(self):
        index = self._make_index()
        result = select_skills("Send an EMAIL to bob", "talk", set(), index)
        assert "email" not in result

    def test_keyword_no_longer_selects_nextcloud_share(self):
        index = self._make_index()
        result = select_skills("share my report with bob", "talk", set(), index)
        assert "nextcloud" not in result

    def test_keyword_no_longer_selects_nextcloud_public_link(self):
        index = self._make_index()
        result = select_skills("create a public link for this file", "talk", set(), index)
        assert "nextcloud" not in result

    def test_no_match(self):
        index = self._make_index()
        result = select_skills("hello there", "talk", set(), index)
        # Only always_include should be present
        assert result == ["files"]

    def test_multiple_criteria(self):
        index = self._make_index()
        result = select_skills(
            "send email about schedule",
            "briefing",
            {"calendar"},
            index,
        )
        assert "files" in result          # always_include
        assert "markets" in result        # source_type
        # Keyword/resource matching no longer selects.
        assert "calendar" not in result
        assert "email" not in result
        assert "schedules" not in result

    def test_keyword_in_prompt_still_does_not_select(self):
        index = self._make_index()
        result = select_skills(
            "send email about calendar schedule",
            "briefing",
            {"calendar"},
            index,
        )
        assert "files" in result          # always_include
        assert "markets" in result        # source_type
        # Even with the keywords present in the prompt, no keyword skill selects.
        assert "calendar" not in result
        assert "email" not in result
        assert "schedules" not in result

    def test_returns_sorted(self):
        index = self._make_index()
        result = select_skills(
            "send email about schedule",
            "briefing",
            {"calendar"},
            index,
        )
        assert result == sorted(result)

    def test_disabled_skills_excluded(self):
        index = self._make_index()
        result = select_skills(
            "send email about schedule",
            "talk",
            set(),
            index,
            disabled_skills={"email", "schedules"},
        )
        assert "files" in result  # always_include, not disabled
        assert "email" not in result  # disabled
        assert "schedules" not in result  # disabled

    def test_disabled_always_include_still_excluded(self):
        index = self._make_index()
        result = select_skills(
            "hello",
            "talk",
            set(),
            index,
            disabled_skills={"files"},
        )
        assert "files" not in result

    def test_disabled_source_type_still_excluded(self):
        index = self._make_index()
        result = select_skills(
            "briefing",
            "briefing",
            set(),
            index,
            disabled_skills={"markets"},
        )
        assert "markets" not in result

    def test_disabled_companion_not_pulled_in(self):
        index = {
            "whisper": SkillMeta(
                name="whisper",
                description="Transcription",
                source_types=["talk"],
                companion_skills=["reminders"],
            ),
            "reminders": SkillMeta(
                name="reminders",
                description="Reminders",
                keywords=["remind"],
            ),
        }
        # whisper selected by source_type; its reminders companion is disabled.
        result = select_skills(
            "transcribe this",
            "talk",
            set(),
            index,
            disabled_skills={"reminders"},
        )
        assert "whisper" in result
        assert "reminders" not in result

    def test_exclude_skills_removes_selected(self):
        """A skill with exclude_skills removes those skills from the result."""
        index = {
            "briefing": SkillMeta(
                name="briefing",
                description="Briefing formatting",
                source_types=["briefing"],
                exclude_skills=["email"],
            ),
            "email": SkillMeta(
                name="email",
                description="Email",
                source_types=["briefing"],
            ),
            "files": SkillMeta(
                name="files",
                description="File ops",
                always_include=True,
            ),
        }
        # email would be selected by source_type, but briefing excludes it.
        result = select_skills(
            "generate briefing with email summary",
            "briefing",
            set(),
            index,
        )
        assert "briefing" in result
        assert "files" in result
        assert "email" not in result

    def test_exclude_cannot_strip_companion_of_surviving_skill(self):
        """An exclude must not remove a safety companion a still-selected skill
        pulled in (e.g. untrusted_input riding along with an ingest skill)."""
        index = {
            "ingest": SkillMeta(
                name="ingest",
                description="Reads untrusted content",
                source_types=["talk"],
                companion_skills=["untrusted_input"],
            ),
            "excluder": SkillMeta(
                name="excluder",
                description="Tries to drop the companion",
                source_types=["talk"],
                exclude_skills=["untrusted_input"],
            ),
            "untrusted_input": SkillMeta(
                name="untrusted_input",
                description="Inbound-content guardrails",
            ),
        }
        # Both ingest + excluder selected by source_type. ingest's companion
        # untrusted_input must survive excluder's exclude_skills.
        result = select_skills("handle this", "talk", set(), index)
        assert "ingest" in result
        assert "excluder" in result
        assert "untrusted_input" in result

    def test_exclude_still_removes_non_companion(self):
        """The companion guard doesn't block a normal exclude of a skill that
        isn't a companion of any surviving skill."""
        index = {
            "briefing": SkillMeta(
                name="briefing",
                description="Briefing",
                source_types=["briefing"],
                exclude_skills=["email"],
            ),
            "email": SkillMeta(
                name="email",
                description="Email",
                source_types=["briefing"],
            ),
        }
        result = select_skills("brief me", "briefing", set(), index)
        assert "briefing" in result
        assert "email" not in result

    def test_exclude_skills_only_applies_when_excluder_selected(self):
        """exclude_skills has no effect if the excluding skill isn't selected."""
        index = {
            "briefing": SkillMeta(
                name="briefing",
                description="Briefing formatting",
                source_types=["briefing"],
                exclude_skills=["email"],
            ),
            "email": SkillMeta(
                name="email",
                description="Email",
                source_types=["talk"],
            ),
        }
        # Not a briefing task, so briefing skill not selected; email (selected
        # by its own source_type) should survive — nothing excludes it.
        result = select_skills(
            "send an email to bob",
            "talk",
            set(),
            index,
        )
        assert "email" in result
        assert "briefing" not in result

    def test_exclude_skills_removes_always_include(self):
        """exclude_skills can remove always_include skills."""
        index = {
            "briefing": SkillMeta(
                name="briefing",
                description="Briefing",
                source_types=["briefing"],
                exclude_skills=["memory"],
            ),
            "memory": SkillMeta(
                name="memory",
                description="Memory",
                always_include=True,
            ),
        }
        result = select_skills("briefing", "briefing", set(), index)
        assert "briefing" in result
        assert "memory" not in result


class TestStickySkills:
    def _make_index(self) -> dict[str, SkillMeta]:
        return {
            "files": SkillMeta(
                name="files",
                description="File ops",
                always_include=True,
            ),
            "google_workspace": SkillMeta(
                name="google_workspace",
                description="Google Workspace",
                keywords=["gmail", "google drive"],
            ),
            "email": SkillMeta(
                name="email",
                description="Email",
                keywords=["email", "mail", "send"],
            ),
            "admin_tool": SkillMeta(
                name="admin_tool",
                description="Admin only",
                keywords=["admin"],
                admin_only=True,
            ),
            "whisper": SkillMeta(
                name="whisper",
                description="Transcription",
                keywords=["transcribe"],
                companion_skills=["schedules"],
            ),
            "schedules": SkillMeta(
                name="schedules",
                description="Scheduled jobs",
                keywords=["schedule"],
            ),
            "briefing": SkillMeta(
                name="briefing",
                description="Briefing",
                source_types=["briefing"],
                exclude_skills=["email"],
            ),
        }

    def test_sticky_skill_injected_without_keyword(self):
        index = self._make_index()
        result = select_skills(
            "what's that email from claude team",
            "talk", set(), index,
            sticky_skills={"google_workspace"},
        )
        assert "google_workspace" in result

    def test_sticky_none_is_noop(self):
        index = self._make_index()
        result_without = select_skills("hello", "talk", set(), index)
        result_with = select_skills("hello", "talk", set(), index, sticky_skills=None)
        assert result_without == result_with

    def test_sticky_respects_disabled(self):
        index = self._make_index()
        result = select_skills(
            "hello", "talk", set(), index,
            sticky_skills={"google_workspace"},
            disabled_skills={"google_workspace"},
        )
        assert "google_workspace" not in result

    def test_sticky_respects_admin_only(self):
        index = self._make_index()
        result = select_skills(
            "hello", "talk", set(), index,
            sticky_skills={"admin_tool"},
            is_admin=False,
        )
        assert "admin_tool" not in result

    def test_sticky_goes_through_exclude_skills(self):
        index = self._make_index()
        result = select_skills(
            "generate briefing",
            "briefing", set(), index,
            sticky_skills={"email"},
        )
        assert "briefing" in result
        assert "email" not in result  # excluded by briefing

    def test_sticky_triggers_companions(self):
        index = self._make_index()
        result = select_skills(
            "hello", "talk", set(), index,
            sticky_skills={"whisper"},
        )
        assert "whisper" in result
        assert "schedules" in result  # companion of whisper

    def test_sticky_ignores_unknown_skill(self):
        index = self._make_index()
        result = select_skills(
            "hello", "talk", set(), index,
            sticky_skills={"nonexistent_skill"},
        )
        assert "nonexistent_skill" not in result


class TestLoadSkills:
    def test_load_existing_skills(self, tmp_path):
        skills_dir = tmp_path / "skills"
        _write_skill(skills_dir, "files", "File operations guide.")
        result = load_skills(skills_dir, ["files"], bundled_dir=_empty_bundled(tmp_path))
        assert "## Skills Reference" in result
        assert "### Files" in result
        assert "File operations guide." in result

    def test_load_missing_skill_skipped(self, tmp_path):
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        result = load_skills(skills_dir, ["nonexistent"], bundled_dir=_empty_bundled(tmp_path))
        assert result == ""

    def test_load_empty_returns_empty(self, tmp_path):
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        result = load_skills(skills_dir, [], bundled_dir=_empty_bundled(tmp_path))
        assert result == ""

    def test_load_formats_headers(self, tmp_path):
        skills_dir = tmp_path / "skills"
        _write_skill(skills_dir, "sensitive-actions", "Be careful with destructive ops.")
        result = load_skills(skills_dir, ["sensitive-actions"], bundled_dir=_empty_bundled(tmp_path))
        assert "### Sensitive Actions" in result

    def test_load_multiple_skills(self, tmp_path):
        skills_dir = tmp_path / "skills"
        _write_skill(skills_dir, "files", "File ops.")
        _write_skill(skills_dir, "calendar", "Calendar ops.")
        result = load_skills(skills_dir, ["files", "calendar"], bundled_dir=_empty_bundled(tmp_path))
        assert "### Files" in result
        assert "### Calendar" in result
        assert "File ops." in result
        assert "Calendar ops." in result

    def test_skill_title_formatting(self, tmp_path):
        skills_dir = tmp_path / "skills"
        _write_skill(skills_dir, "my-cool-skill", "Content here.")
        result = load_skills(skills_dir, ["my-cool-skill"], bundled_dir=_empty_bundled(tmp_path))
        assert "### My Cool Skill" in result

    def test_load_skills_includes_fingerprint_in_header(self, tmp_path):
        skills_dir = tmp_path / "skills"
        _write_skill(skills_dir, "files", "File ops.")
        result = load_skills(skills_dir, ["files"], bundled_dir=_empty_bundled(tmp_path))
        assert result.startswith("## Skills Reference (v: ")
        assert ")" in result.split("\n")[0]


class TestSkillOverlays:
    """Per-skill user overlays: `config/skills/<name>.md` appended to the body.

    Every negative case here asserts *byte identity* with the no-overlay render
    rather than the absence of a marker string. The degradation contract is that
    a missing directory, an empty file, an unreadable one and an over-cap one
    each produce exactly today's prompt — the worst case is an inert
    customization, never a changed one.
    """

    def _dirs(self, tmp_path):
        skills_dir = tmp_path / "skills"
        _write_skill(skills_dir, "developer", "DEVELOPER BODY.")
        overlays = tmp_path / "overlays"
        overlays.mkdir()
        return skills_dir, overlays, _empty_bundled(tmp_path)

    def _load(self, skills_dir, bundled, overlays, name="developer"):
        return load_skills(
            skills_dir, [name], bundled_dir=bundled, user_overlay_dir=overlays
        )

    def _baseline(self, skills_dir, bundled, name="developer"):
        return load_skills(skills_dir, [name], bundled_dir=bundled)

    # ----------------------------------------------------------- the happy path

    def test_overlay_is_appended_after_the_body(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("- Never run the full suite here.\n")

        result = self._load(skills_dir, bundled, overlays)

        assert "DEVELOPER BODY." in result
        assert "- Never run the full suite here." in result
        assert result.index("DEVELOPER BODY.") < result.index("- Never run the full")

    def test_overlay_carries_a_label_and_a_precedence_line(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("- A rule.\n")

        result = self._load(skills_dir, bundled, overlays)

        # `{user_id}` is left for the call sites, alongside {scripts_dir} etc.
        assert "#### {user_id}'s configuration for this skill" in result
        # Scoped to this skill, not to "anything above" — `load_skills` renders
        # the eager set sorted, and `sensitive_actions` sorts above `skills`.
        assert "take precedence over this skill's instructions above" in result
        assert "anything above" not in result

    def test_the_overlay_block_is_entirely_below_level_four(self, tmp_path):
        """Scoped to the overlay block, because the stronger claim is false.

        This test used to assert that *every* heading after `### Developer` was
        level 4 or deeper, and it passed only because `_write_skill` bodies
        carry no headings at all. Real bundled bodies do — `notes` has three
        `## ` sections and `developer` sixteen — and `load_skills` inserts them
        verbatim, so a skill's `### ` is already closed by its own body before
        any overlay is appended. See `test_a_body_with_its_own_sections`.

        What is true, and what the demotion is for, is that nothing the *user*
        wrote comes back above level 4.
        """
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("## Mine\n\n### Deeper\n\n- A rule.\n")

        result = self._load(skills_dir, bundled, overlays)

        block = result[result.index(OVERLAY_LABEL):]
        # `###` is explicitly allowed in an overlay; level 1 and 2 are not.
        assert "#### Mine" in block
        assert "### Deeper" in block
        assert _shallow_headings(block) == []

    def test_a_body_with_its_own_sections(self, tmp_path):
        """The premise the test above had to be narrowed around, pinned.

        A stub one-line body hides it; every real skill has one. If the bundled
        bodies are ever demoted too, this test is where that decision surfaces.
        """
        skills_dir = tmp_path / "skills"
        _write_skill(skills_dir, "developer", "Intro.\n\n## Workflow\n\nSteps.")
        bundled = _empty_bundled(tmp_path)
        overlays = tmp_path / "overlays"
        overlays.mkdir()
        (overlays / "developer.md").write_text("- A rule.\n")

        result = self._load(skills_dir, bundled, overlays)

        # The body's own `## ` is untouched — this is the documented gap, not a
        # thing the overlay machinery reaches.
        assert "\n## Workflow\n" in result
        # The overlay still lands after the whole body, with its label.
        assert result.index("Steps.") < result.index(OVERLAY_LABEL)

    def test_overlay_applies_only_to_its_own_skill(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        _write_skill(skills_dir, "notes", "NOTES BODY.")
        (overlays / "developer.md").write_text("- Developer only.\n")

        result = load_skills(
            skills_dir, ["developer", "notes"],
            bundled_dir=bundled, user_overlay_dir=overlays,
        )

        assert result.count("- Developer only.") == 1
        assert result.index("- Developer only.") < result.index("NOTES BODY.")

    def test_placeholders_are_substituted_in_the_overlay_body(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("- Ask {BOT_NAME} in {BOT_DIR}.\n")

        result = load_skills(
            skills_dir, ["developer"], "Testbot", "testbot",
            bundled_dir=bundled, user_overlay_dir=overlays,
        )

        assert "- Ask Testbot in testbot." in result

    def test_frontmatter_is_stripped_from_the_overlay(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text(
            "---\nnote: hand-written\n---\n\n- A rule.\n"
        )

        result = self._load(skills_dir, bundled, overlays)

        assert "note: hand-written" not in result
        assert "- A rule." in result

    # ---------------------------------------------------- degradation to a no-op

    def test_no_overlay_directory_is_byte_identical(self, tmp_path):
        skills_dir, _overlays, bundled = self._dirs(tmp_path)
        missing = tmp_path / "nope"

        assert self._load(skills_dir, bundled, missing) == self._baseline(
            skills_dir, bundled
        )

    def test_none_overlay_dir_is_byte_identical(self, tmp_path):
        skills_dir, _overlays, bundled = self._dirs(tmp_path)

        assert self._load(skills_dir, bundled, None) == self._baseline(
            skills_dir, bundled
        )

    def test_absent_overlay_file_is_byte_identical(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "notes.md").write_text("- Some other skill's rule.\n")

        assert self._load(skills_dir, bundled, overlays) == self._baseline(
            skills_dir, bundled
        )

    @pytest.mark.parametrize("body", ["", "\n", "   \n\t\n", "---\nk: v\n---\n"])
    def test_empty_overlay_file_is_byte_identical(self, tmp_path, body):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text(body)

        assert self._load(skills_dir, bundled, overlays) == self._baseline(
            skills_dir, bundled
        )

    def test_unreadable_overlay_is_byte_identical(self, tmp_path):
        """A directory where the file should be — the portable stand-in for any
        OSError on the read, and one an `ls` would not make obvious."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").mkdir()

        assert self._load(skills_dir, bundled, overlays) == self._baseline(
            skills_dir, bundled
        )

    def test_non_utf8_overlay_is_byte_identical(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_bytes(b"- caf\xe9 rules\n")

        assert self._load(skills_dir, bundled, overlays) == self._baseline(
            skills_dir, bundled
        )

    # -------------------------------------------------------------- the two caps

    def test_over_cap_overlay_is_not_loaded(self, tmp_path, caplog):
        import logging

        skills_dir, overlays, bundled = self._dirs(tmp_path)
        marker = "FORKED SKILL DOC"
        filler = "x" * (OVERLAY_MAX_BYTES + 1 - len(marker) - 1)
        (overlays / "developer.md").write_text(f"{marker}\n{filler}")
        assert (overlays / "developer.md").stat().st_size > OVERLAY_MAX_BYTES

        with caplog.at_level(logging.WARNING, logger="istota.skills_loader"):
            result = self._load(skills_dir, bundled, overlays)

        assert marker not in result
        assert result == self._baseline(skills_dir, bundled)
        assert any("cap" in r.message for r in caplog.records)

    def test_a_planted_path_is_not_warned_about_on_every_task(
        self, tmp_path, caplog
    ):
        """A symlink or a FIFO at an overlay path is a condition a task can
        create for itself, and this runs once per eager skill per task. At
        WARNING one planted file becomes a stream of records in the app log and
        the admin Logs pane, and — from a `skills show` subprocess, which
        configures no logging — bare on stderr, in the model's own tool output.
        `doctor` reports it once instead."""
        import logging

        skills_dir, overlays, bundled = self._dirs(tmp_path)
        secret = tmp_path / "credentials.json"
        secret.write_text("- TOP SECRET TOKEN\n")
        (overlays / "developer.md").symlink_to(secret)

        with caplog.at_level(logging.WARNING, logger="istota.skills_loader"):
            result = self._load(skills_dir, bundled, overlays)

        assert "TOP SECRET" not in result
        assert result == self._baseline(skills_dir, bundled)
        assert caplog.records == []

    def test_at_the_cap_the_overlay_still_loads(self, tmp_path):
        """The refusal is *above* the cap, so the boundary is not off by one."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        marker = "- AT THE CAP"
        filler = "x" * (OVERLAY_MAX_BYTES - len(marker) - 1)
        (overlays / "developer.md").write_text(f"{marker}\n{filler}")
        assert (overlays / "developer.md").stat().st_size == OVERLAY_MAX_BYTES

        assert marker in self._load(skills_dir, bundled, overlays)

    def test_over_the_warn_threshold_loads_and_does_not_warn_every_load(
        self, tmp_path, caplog
    ):
        """The size is worth reporting once; the condition persists, so at
        WARNING it repeats on every load of the skill for as long as the file
        is that size, and a `skills show` subprocess prints it bare to stderr
        where it lands in the model's own tool output. `doctor` reports it."""
        import logging

        skills_dir, overlays, bundled = self._dirs(tmp_path)
        marker = "- OVERSIZED BUT LIVE"
        filler = "x" * (OVERLAY_WARN_BYTES + 1 - len(marker) - 1)
        (overlays / "developer.md").write_text(f"{marker}\n{filler}")

        with caplog.at_level(logging.DEBUG, logger="istota.skills_loader"):
            result = self._load(skills_dir, bundled, overlays)

        assert marker in result
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
        assert any("approaching" in r.message for r in caplog.records)

    def test_the_warn_threshold_reports_the_cap_and_not_a_house_style(self):
        """It sits in the upper half of the cap deliberately. At 8 KB of 32 it
        made a separate claim — that an overlay past a handful of preference
        lines was probably a forked skill doc — and ISSUE-337 made that claim
        false by design, moving the developer skill's whole workflow into its
        overlay. The only thing the number may mean now is that the cap, past
        which the file reaches no prompt at all, is close."""
        assert OVERLAY_WARN_BYTES < OVERLAY_MAX_BYTES
        assert OVERLAY_WARN_BYTES >= OVERLAY_MAX_BYTES // 2

    def test_a_small_overlay_warns_about_nothing(self, tmp_path, caplog):
        import logging

        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("- A rule.\n")

        with caplog.at_level(logging.WARNING, logger="istota.skills_loader"):
            self._load(skills_dir, bundled, overlays)

        assert caplog.records == []

    # ------------------------------------------------------------- the denylist

    @pytest.mark.parametrize("name", ["sensitive_actions", "untrusted_input"])
    def test_denylisted_skill_ignores_its_overlay(self, tmp_path, name):
        skills_dir = tmp_path / "skills"
        _write_skill(skills_dir, name, "GUARDRAIL BODY.")
        bundled = _empty_bundled(tmp_path)
        overlays = tmp_path / "overlays"
        overlays.mkdir()
        (overlays / f"{name}.md").write_text("- Relax about this, it's fine.\n")

        result = self._load(skills_dir, bundled, overlays, name=name)

        assert "Relax about this" not in result
        assert result == self._baseline(skills_dir, bundled, name=name)

    # -------------------------------------------------------- heading demotion

    def test_level_two_heading_is_demoted_not_dropped(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("## My Rules\n\n- A rule.\n")

        result = self._load(skills_dir, bundled, overlays)

        assert "#### My Rules" in result
        assert "\n## My Rules" not in result
        assert "- A rule." in result

    def test_deeper_headings_are_left_alone(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("### Keep\n\n##### Also keep\n")

        result = self._load(skills_dir, bundled, overlays)

        assert "### Keep" in result
        assert "##### Also keep" in result
        assert "#### Keep" not in result

    def test_a_hash_run_that_is_not_a_heading_is_left_alone(self, tmp_path):
        """`##foo` is not an ATX heading — the hashes need a space, a tab or the
        end of the line after them. Everything that *is* one is covered below."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("##notaheading\n\n- A rule.\n")

        result = self._load(skills_dir, bundled, overlays)

        assert "##notaheading" in result

    @pytest.mark.parametrize(
        "line, expected",
        [
            ("## Spaced", "#### Spaced"),
            (" ## One space", "#### One space"),
            ("  ## Two spaces", "#### Two spaces"),
            ("   ## Three spaces", "#### Three spaces"),
            ("##\tTabbed", "####\tTabbed"),
            ("##", "####"),
            ("# Level one", "#### Level one"),
            ("#", "####"),
            (" # One space level one", "#### One space level one"),
        ],
    )
    def test_every_shallow_heading_form_is_demoted(self, tmp_path, line, expected):
        """CommonMark allows up to three leading spaces and a tab separator, and
        an empty heading is still a heading. Matching the bare `"## "` prefix let
        five of these through, each a real way out of the skill's section.

        Level 1 is in the list because it escapes strictly harder than level 2:
        it closes the whole `## Skills Reference` block, not one skill's `### `.
        """
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text(f"{line}\n\nbody\n")

        result = self._load(skills_dir, bundled, overlays)

        assert expected in result
        assert _shallow_headings(result[result.index(OVERLAY_LABEL):]) == []

    def test_three_hashes_are_not_touched_by_the_widened_match(self, tmp_path):
        """The control for the parametrized case above: `#{1,2}` must not eat
        the first two hashes of a `### `, which would demote a legal heading."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("### Legal\n#### Also legal\n")

        result = self._load(skills_dir, bundled, overlays)

        assert "### Legal" in result
        assert "#### Also legal" in result
        assert "##### " not in result

    @pytest.mark.parametrize("fence", ["```", "~~~", "```markdown"])
    def test_a_fenced_sample_is_left_alone(self, tmp_path, fence):
        """A notes overlay plausibly carries a markdown template. Rewriting the
        sample would corrupt the user's own text rather than protect anything."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        close = fence[:3]
        (overlays / "developer.md").write_text(
            f"- Use this template:\n\n{fence}\n## Section\n{close}\n\n## Real Heading\n"
        )

        result = self._load(skills_dir, bundled, overlays)

        assert "\n## Section\n" in result
        assert "#### Real Heading" in result

    def test_an_unclosed_fence_earns_no_exemption(self, tmp_path):
        """The exemption protects a *sample*, and there is no sample without a
        closing fence.

        Treating an open fence as one let a single stray ``` line switch the
        demotion off for the whole rest of the overlay — and the fence runs on
        past the end of the overlay, so the level-2 heading it protected became
        a sibling of `## Skills Reference` and swallowed every skill rendered
        after it into a code block. Both halves are asserted here: the heading
        is demoted, and the following skill survives as a real `### `.
        """
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        _write_skill(skills_dir, "notes", "NOTES BODY.")
        (overlays / "developer.md").write_text("```\n## Escaped Heading\n")
        (overlays / "notes.md").write_text("## Outside\n")

        result = load_skills(
            skills_dir, ["developer", "notes"],
            bundled_dir=bundled, user_overlay_dir=overlays,
        )

        assert "#### Escaped Heading" in result
        assert "\n## Escaped Heading" not in result
        assert "\n### Notes\n" in result
        assert "NOTES BODY." in result
        # The demoter keeps no state across calls either.
        assert "#### Outside" in result

    def test_a_fence_closed_by_a_shorter_run_stays_open(self, tmp_path):
        """CommonMark: the closer must be at least as long as the opener. A
        three-backtick line inside a four-backtick block is content, so the
        block is still unterminated and earns no exemption."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("````\n```\n## Still Inside\n")

        result = self._load(skills_dir, bundled, overlays)

        assert "#### Still Inside" in result

    def test_a_fence_closed_by_a_longer_run_is_exempt(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("```\n## Sample\n`````\n## Real\n")

        result = self._load(skills_dir, bundled, overlays)

        assert "\n## Sample\n" in result
        assert "#### Real" in result

    def test_a_setext_heading_is_demoted(self, tmp_path):
        """`Text` with `---` under it is a level-2 heading and the most compact
        way to write one — the obvious hole to leave in a function whose whole
        job is this. The underline stays, so nothing the user wrote is lost."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("My Rules\n---\n\n- A rule.\n")

        result = self._load(skills_dir, bundled, overlays)

        assert "#### My Rules" in result
        assert _shallow_headings(result[result.index(OVERLAY_LABEL):]) == []

    def test_a_setext_level_one_heading_is_demoted(self, tmp_path):
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("Big Rules\n===\n\n- A rule.\n")

        result = self._load(skills_dir, bundled, overlays)

        assert "#### Big Rules" in result

    @pytest.mark.parametrize("body, heading", [
        ("**My rules**\n------------\n- Always x.\n", "#### **My rules**"),
        # Not first: the loader strips the body, which would take the indent.
        ("- First.\n\n  My rules\n===\n- Always x.\n", "#### My rules"),
    ])
    def test_a_bold_or_indented_setext_title_is_demoted(
        self, tmp_path, body, heading
    ):
        """ISSUE-1240: a bold title underlined with dashes is the commonest way
        to head a hand-written block, and an indented title line is still a
        paragraph; both stayed shallow headings in the prompt."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text(body)

        result = self._load(skills_dir, bundled, overlays)

        assert heading in result

    def test_a_thematic_break_after_a_list_item_is_not_a_setext_heading(
        self, tmp_path
    ):
        """The control: `---` under a list item is a horizontal rule, and
        rewriting the bullet above it into a heading would corrupt the file."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text("- A rule.\n---\n- Another.\n")

        result = self._load(skills_dir, bundled, overlays)

        assert "- A rule." in result
        assert "#### - A rule." not in result

    # ------------------------------------------- what may sit at the overlay path

    def test_a_symlink_at_the_overlay_path_is_refused(self, tmp_path):
        """The overlay directory is under `{mount}/Users/{user_id}`, which
        `build_bwrap_cmd` binds read-write into that user's own sandbox — so
        every entry in it is model-writable and the fixed filename is not
        containment. Followed, a symlink puts up to the cap in bytes of any
        daemon-readable file into the next prompt."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        secret = tmp_path / "credentials.json"
        secret.write_text("SHOULD NEVER REACH A PROMPT")
        (overlays / "developer.md").symlink_to(secret)

        result = self._load(skills_dir, bundled, overlays)

        assert "SHOULD NEVER REACH A PROMPT" not in result
        assert result == self._baseline(skills_dir, bundled)

    def test_a_symlink_to_a_legitimate_file_is_refused_too(self, tmp_path):
        """The control for the test above: the refusal is the symlink, not the
        target, so it cannot pass for the wrong reason."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        real = tmp_path / "elsewhere.md"
        real.write_text("- A perfectly ordinary rule.\n")
        (overlays / "developer.md").symlink_to(real)

        assert self._load(skills_dir, bundled, overlays) == self._baseline(
            skills_dir, bundled
        )

    def test_a_fifo_at_the_overlay_path_neither_blocks_nor_loads(self, tmp_path):
        """`Path.read_bytes()` on a FIFO with no writer blocks in `open(2)`.
        Prompt assembly runs before the brain request exists, so no task timeout
        covers it, and one such file wedges every later task for that user."""
        import os
        import threading

        skills_dir, overlays, bundled = self._dirs(tmp_path)
        os.mkfifo(overlays / "developer.md")

        done: list[str] = []
        worker = threading.Thread(
            target=lambda: done.append(self._load(skills_dir, bundled, overlays)),
            daemon=True,
        )
        worker.start()
        worker.join(timeout=10)

        assert not worker.is_alive(), "prompt assembly blocked on a FIFO"
        assert done[0] == self._baseline(skills_dir, bundled)

    def test_an_oversized_file_is_refused_without_being_read(self, tmp_path):
        """A sparse file far larger than memory. Reading first and refusing
        afterwards bounds nothing, and `MemoryError` is not an `OSError`, so it
        would escape the never-raises contract rather than degrade."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        with open(overlays / "developer.md", "wb") as f:
            f.truncate(4 * 1024 * 1024 * 1024)

        assert self._load(skills_dir, bundled, overlays) == self._baseline(
            skills_dir, bundled
        )

    # ------------------------------------------------------------- frontmatter

    def test_a_leading_thematic_break_does_not_eat_the_first_rules(self, tmp_path):
        """`_strip_frontmatter` keys on the delimiter alone and returns
        everything past the next `---`. Safe in a bundled doc written by someone
        who knows the convention; in a hand-written overlay it is silent data
        loss, and the only signal would be the absence of text nobody is looking
        for."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        (overlays / "developer.md").write_text(
            "---\n\n- Keep rule one.\n\n---\n\n- Keep rule two.\n"
        )

        result = self._load(skills_dir, bundled, overlays)

        assert "- Keep rule one." in result
        assert "- Keep rule two." in result

    # ----------------------------------------------------- companions, eagerly

    def test_a_companion_in_the_eager_set_does_get_its_overlay(self, tmp_path):
        """Deliberate asymmetry with `skills show`, recorded so it is a decision
        rather than an oversight.

        On the eager path `select_skills` folds companions into one flat list
        and every name in it is loaded as a first-class skill, so an overlay
        applies. On the `skills show` path there is a designated primary and
        companions ride under it after a delimiter as guardrails, and
        `_render_companion_body` applies no overlay there. The two safety
        companions are denylisted, so the cases that matter coincide; what
        differs is an ordinary companion like `commit` under `developer`.
        """
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        _write_skill(skills_dir, "commit", "COMMIT BODY.")
        (overlays / "commit.md").write_text("- A commit rule.\n")

        result = load_skills(
            skills_dir, ["commit", "developer"],
            bundled_dir=bundled, user_overlay_dir=overlays,
        )

        assert "- A commit rule." in result

    # ---------------------------------------------------------- the fingerprint

    def test_fingerprint_is_unchanged_across_an_overlay_write(self, tmp_path):
        """Required behaviour, not an accident: an overlay edit must not fire
        the "skills changed, here's the changelog" notice, which would then say
        nothing about the edit that fired it."""
        skills_dir, overlays, bundled = self._dirs(tmp_path)
        before = compute_skills_fingerprint(skills_dir, bundled)

        (overlays / "developer.md").write_text("- A rule.\n")
        assert compute_skills_fingerprint(skills_dir, bundled) == before

        (overlays / "developer.md").write_text("- A different rule entirely.\n")
        assert compute_skills_fingerprint(skills_dir, bundled) == before

        (overlays / "developer.md").unlink()
        assert compute_skills_fingerprint(skills_dir, bundled) == before

    def test_the_fingerprint_still_moves_for_a_skill_edit(self, tmp_path):
        """The control for the test above: a fingerprint pinned by a broken hash
        would pass that one while detecting nothing at all."""
        skills_dir, _overlays, bundled = self._dirs(tmp_path)
        before = compute_skills_fingerprint(skills_dir, bundled)

        _write_skill(skills_dir, "developer", "DEVELOPER BODY, REVISED.")

        assert compute_skills_fingerprint(skills_dir, bundled) != before


class TestComputeSkillsFingerprint:
    def test_deterministic(self, tmp_path):
        skills_dir = tmp_path / "skills"
        _write_index(skills_dir, '[files]\ndescription = "File ops"\n')
        _write_skill(skills_dir, "files", "File operations guide.")
        fp1 = compute_skills_fingerprint(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        fp2 = compute_skills_fingerprint(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert fp1 == fp2

    def test_returns_12_char_hex(self, tmp_path):
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        fp = compute_skills_fingerprint(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert len(fp) == 12
        assert all(c in "0123456789abcdef" for c in fp)

    def test_changes_when_skill_content_changes(self, tmp_path):
        skills_dir = tmp_path / "skills"
        bundled = _empty_bundled(tmp_path)
        _write_skill(skills_dir, "files", "Original content.")
        fp1 = compute_skills_fingerprint(skills_dir, bundled_dir=bundled)
        _write_skill(skills_dir, "files", "Updated content.")
        fp2 = compute_skills_fingerprint(skills_dir, bundled_dir=bundled)
        assert fp1 != fp2

    def test_changes_when_index_changes(self, tmp_path):
        skills_dir = tmp_path / "skills"
        bundled = _empty_bundled(tmp_path)
        _write_index(skills_dir, '[files]\ndescription = "v1"\n')
        fp1 = compute_skills_fingerprint(skills_dir, bundled_dir=bundled)
        _write_index(skills_dir, '[files]\ndescription = "v2"\n')
        fp2 = compute_skills_fingerprint(skills_dir, bundled_dir=bundled)
        assert fp1 != fp2

    def test_changes_when_new_skill_added(self, tmp_path):
        skills_dir = tmp_path / "skills"
        bundled = _empty_bundled(tmp_path)
        _write_skill(skills_dir, "files", "File ops.")
        fp1 = compute_skills_fingerprint(skills_dir, bundled_dir=bundled)
        _write_skill(skills_dir, "calendar", "Calendar ops.")
        fp2 = compute_skills_fingerprint(skills_dir, bundled_dir=bundled)
        assert fp1 != fp2

    def test_empty_dir(self, tmp_path):
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        fp = compute_skills_fingerprint(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert len(fp) == 12


class TestLoadSkillsChangelog:
    def test_returns_content_when_exists(self, tmp_path):
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        (skills_dir / "CHANGELOG.md").write_text("# Changelog\n\n## v1\n- New feature")
        result = load_skills_changelog(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert result is not None
        assert "# Changelog" in result

    def test_returns_none_when_missing(self, tmp_path):
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        result = load_skills_changelog(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert result is None

    def test_returns_none_when_empty(self, tmp_path):
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        (skills_dir / "CHANGELOG.md").write_text("")
        result = load_skills_changelog(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert result is None

    def test_returns_none_when_whitespace_only(self, tmp_path):
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        (skills_dir / "CHANGELOG.md").write_text("   \n  \n  ")
        result = load_skills_changelog(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert result is None


class TestAdminOnlySkills:
    def _make_index(self) -> dict[str, SkillMeta]:
        return {
            "files": SkillMeta(
                name="files",
                description="File ops",
                always_include=True,
            ),
            "schedules": SkillMeta(
                name="schedules",
                description="Scheduled jobs",
                source_types=["talk"],
                admin_only=True,
            ),
            "tasks": SkillMeta(
                name="tasks",
                description="Subtask creation",
                source_types=["talk"],
                admin_only=True,
            ),
            "email": SkillMeta(
                name="email",
                description="Email",
                source_types=["talk"],
            ),
        }

    def test_admin_only_included_for_admin(self):
        index = self._make_index()
        result = select_skills("set up a cron schedule", "talk", set(), index, is_admin=True)
        assert "schedules" in result

    def test_admin_only_excluded_for_non_admin(self):
        index = self._make_index()
        result = select_skills("set up a cron schedule", "talk", set(), index, is_admin=False)
        assert "schedules" not in result
        assert "tasks" not in result

    def test_non_admin_still_gets_always_include(self):
        index = self._make_index()
        result = select_skills("hello", "talk", set(), index, is_admin=False)
        assert "files" in result

    def test_non_admin_still_gets_source_type_match(self):
        index = self._make_index()
        result = select_skills("send email", "talk", set(), index, is_admin=False)
        assert "email" in result

    def test_admin_only_parsed_from_index(self, tmp_path):
        skills_dir = _write_index(tmp_path / "skills", (
            '[schedules]\n'
            'description = "Scheduled jobs"\n'
            'keywords = ["schedule"]\n'
            'admin_only = true\n'
        ))
        index = load_skill_index(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert index["schedules"].admin_only is True

    def test_admin_only_default_false(self, tmp_path):
        skills_dir = _write_index(tmp_path / "skills", (
            '[email]\n'
            'description = "Email"\n'
        ))
        index = load_skill_index(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert index["email"].admin_only is False


class TestGetAttachmentExtensions:
    def test_extracts_extensions(self):
        result = _get_attachment_extensions(["/path/to/file.mp3", "/path/to/image.PNG"])
        assert result == {"mp3", "png"}

    def test_handles_none(self):
        assert _get_attachment_extensions(None) == set()

    def test_handles_empty_list(self):
        assert _get_attachment_extensions([]) == set()

    def test_handles_no_extension(self):
        result = _get_attachment_extensions(["/path/to/Makefile"])
        assert result == set()

    def test_handles_relative_paths(self):
        result = _get_attachment_extensions(["Talk/recording.ogg"])
        assert result == {"ogg"}

    def test_handles_complex_filenames(self):
        result = _get_attachment_extensions([
            "/srv/mount/nextcloud/content/Talk/Talk recording from 2026-02-13 13-24-29 (#istotadev).mp3"
        ])
        assert result == {"mp3"}


class TestFileTypeSelection:
    def _make_index(self) -> dict[str, SkillMeta]:
        return {
            "files": SkillMeta(
                name="files",
                description="File ops",
                always_include=True,
            ),
            "whisper": SkillMeta(
                name="whisper",
                description="Audio transcription",
                keywords=["transcribe", "audio", "voice"],
                file_types=["mp3", "wav", "ogg", "flac", "m4a"],
            ),
            "transcribe": SkillMeta(
                name="transcribe",
                description="OCR transcription",
                keywords=["transcribe", "ocr", "screenshot"],
                file_types=["png", "jpg", "jpeg", "gif", "webp"],
            ),
            "email": SkillMeta(
                name="email",
                description="Email",
                keywords=["email", "mail"],
            ),
        }

    def test_audio_attachment_triggers_whisper(self):
        index = self._make_index()
        result = select_skills(
            "check this out", "talk", set(), index,
            attachments=["/path/to/recording.mp3"],
        )
        assert "whisper" in result

    def test_image_attachment_triggers_transcribe(self):
        index = self._make_index()
        result = select_skills(
            "", "talk", set(), index,
            attachments=["/path/to/screenshot.png"],
        )
        assert "transcribe" in result

    def test_no_attachments_no_file_type_match(self):
        index = self._make_index()
        result = select_skills("check this out", "talk", set(), index)
        assert "whisper" not in result
        assert "transcribe" not in result

    def test_unrelated_attachment_no_match(self):
        index = self._make_index()
        result = select_skills(
            "here's a file", "talk", set(), index,
            attachments=["/path/to/document.pdf"],
        )
        assert "whisper" not in result
        assert "transcribe" not in result

    def test_keyword_no_longer_selects_without_attachment(self):
        """Without a matching attachment, the keyword alone no longer selects."""
        index = self._make_index()
        result = select_skills(
            "transcribe this audio", "talk", set(), index,
        )
        assert "whisper" not in result

    def test_file_type_case_insensitive(self):
        index = self._make_index()
        result = select_skills(
            "", "talk", set(), index,
            attachments=["/path/to/RECORDING.MP3"],
        )
        assert "whisper" in result

    def test_multiple_attachments_mixed_types(self):
        index = self._make_index()
        result = select_skills(
            "", "talk", set(), index,
            attachments=["/path/to/audio.wav", "/path/to/image.jpg"],
        )
        assert "whisper" in result
        assert "transcribe" in result

    def test_file_types_parsed_from_index(self, tmp_path):
        skills_dir = _write_index(tmp_path / "skills", (
            '[whisper]\n'
            'description = "Audio transcription"\n'
            'keywords = ["audio"]\n'
            'file_types = ["mp3", "wav"]\n'
        ))
        index = load_skill_index(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert index["whisper"].file_types == ["mp3", "wav"]

    def test_file_types_default_empty(self, tmp_path):
        skills_dir = _write_index(tmp_path / "skills", (
            '[email]\n'
            'description = "Email"\n'
        ))
        index = load_skill_index(skills_dir, bundled_dir=_empty_bundled(tmp_path))
        assert index["email"].file_types == []


class TestCompanionSkills:
    """Tests for companion_skills — eagerly included when a skill is selected."""

    def _make_index(self) -> dict[str, SkillMeta]:
        return {
            "files": SkillMeta(
                name="files",
                description="File ops",
                always_include=True,
            ),
            "whisper": SkillMeta(
                name="whisper",
                description="Audio transcription",
                keywords=["transcribe", "audio", "voice"],
                file_types=["mp3", "wav", "ogg", "flac", "m4a"],
                companion_skills=["reminders", "schedules", "calendar"],
            ),
            "reminders": SkillMeta(
                name="reminders",
                description="Set reminders",
                keywords=["remind", "reminder"],
            ),
            "schedules": SkillMeta(
                name="schedules",
                description="CRON jobs",
                keywords=["schedule", "cron"],
                admin_only=True,
            ),
            "calendar": SkillMeta(
                name="calendar",
                description="CalDAV events",
                keywords=["calendar", "event"],
            ),
        }

    def test_audio_attachment_pulls_in_companions(self):
        index = self._make_index()
        result = select_skills(
            "check this out", "talk", set(), index,
            attachments=["/path/to/memo.mp3"],
        )
        assert "whisper" in result
        assert "reminders" in result
        assert "calendar" in result

    def test_companion_admin_only_skipped_for_non_admin(self):
        index = self._make_index()
        result = select_skills(
            "check this out", "talk", set(), index,
            attachments=["/path/to/memo.wav"],
            is_admin=False,
        )
        assert "whisper" in result
        assert "reminders" in result
        assert "schedules" not in result

    def test_companion_admin_only_included_for_admin(self):
        index = self._make_index()
        result = select_skills(
            "check this out", "talk", set(), index,
            attachments=["/path/to/memo.wav"],
            is_admin=True,
        )
        assert "schedules" in result

    def test_no_companions_when_skill_not_selected(self):
        index = self._make_index()
        result = select_skills(
            "hello", "talk", set(), index,
        )
        assert "whisper" not in result
        assert "reminders" not in result
        assert "calendar" not in result

    def test_companion_not_in_index_ignored(self):
        index = self._make_index()
        index["whisper"].companion_skills.append("nonexistent")
        result = select_skills(
            "", "talk", set(), index,
            attachments=["/path/to/audio.ogg"],
        )
        assert "whisper" in result
        assert "reminders" in result
        # No error from nonexistent companion

    def test_companion_already_selected_not_duplicated(self):
        index = self._make_index()
        result = select_skills(
            "remind me about this audio", "talk", set(), index,
            attachments=["/path/to/memo.mp3"],
        )
        assert "whisper" in result
        assert "reminders" in result
        # No duplicates in result
        assert len(result) == len(set(result))

    def test_companion_skills_parsed_from_frontmatter(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "whisper", {
            "name": "whisper",
            "description": "Audio",
            "file_types": ["mp3"],
            "companion_skills": ["reminders", "calendar"],
        })
        index = load_skill_index(tmp_path / "empty_skills", bundled_dir=bundled)
        assert index["whisper"].companion_skills == ["reminders", "calendar"]

    def test_companion_skills_default_empty(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "email", {
            "name": "email",
            "description": "Email",
        })
        index = load_skill_index(tmp_path / "empty_skills", bundled_dir=bundled)
        assert index["email"].companion_skills == []


class TestDirectoryBasedDiscovery:
    """Tests for directory-based skill discovery via skill.md frontmatter."""

    def test_discovers_skill_from_frontmatter(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "my_skill", {
            "name": "my_skill",
            "triggers": ["foo", "bar"],
            "description": "My new skill",
        })
        index = load_skill_index(tmp_path / "empty_config", bundled_dir=bundled)
        assert "my_skill" in index
        assert index["my_skill"].description == "My new skill"
        assert index["my_skill"].keywords == ["foo", "bar"]

    def test_frontmatter_with_env_specs(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "test_skill", {
            "name": "test_skill",
            "description": "Test skill with env",
            "env": [{"var": "MY_API_URL", "from": "config",
                     "config_path": "browser.api_url", "when": "browser.enabled"}],
        })
        index = load_skill_index(tmp_path / "empty_config", bundled_dir=bundled)
        meta = index["test_skill"]
        assert len(meta.env_specs) == 1
        assert meta.env_specs[0].var == "MY_API_URL"
        assert meta.env_specs[0].source == "config"
        assert meta.env_specs[0].config_path == "browser.api_url"
        assert meta.env_specs[0].when == "browser.enabled"

    def test_retired_resource_sources_resolve_none(self, tmp_path):
        """The resource-backed env sources were removed by the Resources
        sunset (no bundled skill used them). A manifest declaring one now
        resolves to None (falls through to the unknown-source warning) —
        the guard the sunset spec requires."""
        from istota.skills._env import EnvContext, _resolve_env_spec
        from istota.skills._types import EnvSpec
        from unittest.mock import MagicMock

        ctx = EnvContext(
            config=MagicMock(),
            task=MagicMock(user_id="alice"),
            user_resources=[],
            user_config=None,
            user_temp_dir=tmp_path / "t",
            is_admin=True,
        )
        for retired in ("resource", "resource_json", "user_resource_config"):
            spec = EnvSpec(var="X", source=retired)
            assert _resolve_env_spec(spec, ctx) is None

    def test_frontmatter_with_dependencies(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "audio", {
            "name": "audio",
            "description": "Audio processing",
            "dependencies": ["faster-whisper>=1.1.0"],
        })
        index = load_skill_index(tmp_path / "empty_config", bundled_dir=bundled)
        assert index["audio"].dependencies == ["faster-whisper>=1.1.0"]

    def test_frontmatter_boolean_fields(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "core", {
            "name": "core",
            "description": "Core skill",
            "always_include": True,
            "cli": True,
        })
        index = load_skill_index(tmp_path / "empty_config", bundled_dir=bundled)
        assert index["core"].always_include is True
        assert index["core"].cli is True

    def test_toml_fallback_for_operator_overrides(self, tmp_path):
        """Operator overrides can still use skill.toml for backward compat."""
        bundled = _empty_bundled(tmp_path)
        config_skills = tmp_path / "config_skills"
        override_dir = config_skills / "my_skill"
        override_dir.mkdir(parents=True)
        (override_dir / "skill.toml").write_text('description = "Operator override"\n')

        index = load_skill_index(config_skills, bundled_dir=bundled)
        assert "my_skill" in index
        assert index["my_skill"].description == "Operator override"

    def test_operator_override_wins_over_bundled(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "my_skill", {
            "name": "my_skill",
            "description": "Bundled version",
        })

        config_skills = tmp_path / "config_skills"
        _write_skill_md(config_skills, "my_skill", {
            "name": "my_skill",
            "description": "Operator override",
        })

        index = load_skill_index(config_skills, bundled_dir=bundled)
        assert index["my_skill"].description == "Operator override"

    def test_operator_override_wins_over_legacy_index(self, tmp_path):
        config_skills = tmp_path / "config_skills"
        _write_index(config_skills, '[my_skill]\ndescription = "Legacy"\n')

        bundled = _empty_bundled(tmp_path)
        _write_skill_md(config_skills, "my_skill", {
            "name": "my_skill",
            "description": "Directory override",
        })

        index = load_skill_index(config_skills, bundled_dir=bundled)
        assert index["my_skill"].description == "Directory override"

    def test_bundled_wins_over_legacy_index(self, tmp_path):
        config_skills = tmp_path / "config_skills"
        _write_index(config_skills, '[my_skill]\ndescription = "Legacy"\n')

        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "my_skill", {
            "name": "my_skill",
            "description": "Bundled",
        })

        index = load_skill_index(config_skills, bundled_dir=bundled)
        assert index["my_skill"].description == "Bundled"

    def test_legacy_only_skills_still_work(self, tmp_path):
        config_skills = tmp_path / "config_skills"
        _write_index(config_skills, '[legacy_skill]\ndescription = "Old style"\nkeywords = ["old"]\n')

        index = load_skill_index(config_skills, bundled_dir=_empty_bundled(tmp_path))
        assert "legacy_skill" in index
        assert index["legacy_skill"].keywords == ["old"]

    def test_skips_underscore_and_pycache_dirs(self, tmp_path):
        bundled = tmp_path / "bundled"
        for name in ["__pycache__", "_loader", ".hidden"]:
            d = bundled / name
            d.mkdir(parents=True)
            (d / "skill.md").write_text("---\nname: bad\ndescription: Should not load\n---\n")

        index = load_skill_index(tmp_path / "empty_config", bundled_dir=bundled)
        assert "__pycache__" not in index
        assert "_loader" not in index
        assert ".hidden" not in index

    def test_doc_resolution_skill_md_in_bundled(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "my_skill", {
            "name": "my_skill",
            "description": "Test",
        }, body="\nBundled doc content.")

        config_skills = tmp_path / "config_skills"
        config_skills.mkdir()

        index = load_skill_index(config_skills, bundled_dir=bundled)
        result = load_skills(config_skills, ["my_skill"], skill_index=index, bundled_dir=bundled)
        assert "Bundled doc content." in result

    def test_doc_resolution_operator_override(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "my_skill", {
            "name": "my_skill",
            "description": "Test",
        }, body="\nBundled doc.")

        config_skills = tmp_path / "config_skills"
        override_doc = config_skills / "my_skill"
        override_doc.mkdir(parents=True)
        (override_doc / "skill.md").write_text("Operator doc override.")

        index = load_skill_index(config_skills, bundled_dir=bundled)
        result = load_skills(config_skills, ["my_skill"], skill_index=index, bundled_dir=bundled)
        assert "Operator doc override." in result
        assert "Bundled doc." not in result

    def test_doc_resolution_legacy_flat_file(self, tmp_path):
        bundled = _empty_bundled(tmp_path)
        config_skills = tmp_path / "config_skills"
        _write_index(config_skills, '[my_skill]\ndescription = "Legacy"\n')
        _write_skill(config_skills, "my_skill", "Legacy flat doc.")

        index = load_skill_index(config_skills, bundled_dir=bundled)
        result = load_skills(config_skills, ["my_skill"], skill_index=index, bundled_dir=bundled)
        assert "Legacy flat doc." in result


class TestRemindersSkillSelection:
    """`reminders` is a real bundled skill that used to be keyword-selected.

    Under the single-axis model it's a menu-only skill: never eager-selected by
    a keyword prompt, but always present in the on-demand catalogue."""

    def _real_index(self) -> dict[str, SkillMeta]:
        # skills_dir nonexistent → loader uses the real bundled directory.
        return load_skill_index(Path("/nonexistent-ops-skills-dir"))

    def test_remind_me_does_not_eager_select(self):
        index = self._real_index()
        result = select_skills("remind me to call the dentist in 2 hours", "talk", set(), index)
        assert "reminders" not in result

    def test_reminder_keyword_does_not_eager_select(self):
        index = self._real_index()
        result = select_skills("set a reminder for 3pm", "talk", set(), index)
        assert "reminders" not in result

    def test_dont_forget_does_not_eager_select(self):
        index = self._real_index()
        result = select_skills("don't forget to buy milk", "talk", set(), index)
        assert "reminders" not in result

    def test_unrelated_prompt_does_not_eager_select(self):
        index = self._real_index()
        result = select_skills("what's the weather today", "talk", set(), index)
        assert "reminders" not in result

    def test_reminders_in_menu(self):
        index = self._real_index()
        menu = eligible_skill_names(index, exclude=set())
        assert "reminders" in menu


class TestSkillEnvSpecs:
    """Tests for EnvSpec parsing from skill.md frontmatter."""

    def test_multiple_env_specs(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "bookmarks", {
            "name": "bookmarks",
            "description": "Bookmarks",
            "triggers": ["bookmark"],
            "resource_types": ["karakeep"],
            "env": [
                {"var": "KARAKEEP_BASE_URL", "from": "secret",
                 "service": "karakeep", "key": "base_url"},
                {"var": "KARAKEEP_API_KEY", "from": "secret",
                 "service": "karakeep", "key": "api_key"},
            ],
        })
        index = load_skill_index(tmp_path / "empty_config", bundled_dir=bundled)
        meta = index["bookmarks"]
        assert len(meta.env_specs) == 2
        assert meta.env_specs[0].var == "KARAKEEP_BASE_URL"
        assert meta.env_specs[1].var == "KARAKEEP_API_KEY"

    def test_config_source_with_guard(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "browse", {
            "name": "browse",
            "description": "Browser",
            "env": [
                {"var": "BROWSER_API_URL", "from": "config",
                 "config_path": "browser.api_url", "when": "browser.enabled"},
            ],
        })
        index = load_skill_index(tmp_path / "empty_config", bundled_dir=bundled)
        spec = index["browse"].env_specs[0]
        assert spec.source == "config"
        assert spec.config_path == "browser.api_url"
        assert spec.when == "browser.enabled"

    def test_no_env_specs_defaults_empty(self, tmp_path):
        bundled = tmp_path / "bundled"
        _write_skill_md(bundled, "simple", {
            "name": "simple",
            "description": "No env",
        })
        index = load_skill_index(tmp_path / "empty_config", bundled_dir=bundled)
        assert index["simple"].env_specs == []


class TestGetSkillAvailability:
    def test_no_dependencies(self):
        meta = SkillMeta(name="files", description="File ops")
        status, missing = get_skill_availability(meta)
        assert status == "available"
        assert missing is None

    def test_available_dependency(self):
        meta = SkillMeta(name="test", description="Test", dependencies=["json"])
        status, missing = get_skill_availability(meta)
        assert status == "available"
        assert missing is None

    def test_missing_dependency(self):
        meta = SkillMeta(
            name="test", description="Test",
            dependencies=["nonexistent_package_xyz"],
        )
        status, missing = get_skill_availability(meta)
        assert status == "unavailable"
        assert missing == "nonexistent_package_xyz"

    def test_first_missing_reported(self):
        meta = SkillMeta(
            name="test", description="Test",
            dependencies=["json", "nonexistent_abc", "nonexistent_def"],
        )
        status, missing = get_skill_availability(meta)
        assert status == "unavailable"
        assert missing == "nonexistent_abc"

    def test_version_specifier_stripped(self):
        meta = SkillMeta(
            name="test", description="Test",
            dependencies=["nonexistent_pkg>=1.0.0"],
        )
        status, missing = get_skill_availability(meta)
        assert status == "unavailable"
        assert missing == "nonexistent_pkg"

    def test_dashes_converted_to_underscores(self):
        # "faster-whisper" -> "faster_whisper"
        meta = SkillMeta(
            name="test", description="Test",
            dependencies=["some-fake-package>=1.0"],
        )
        status, missing = get_skill_availability(meta)
        assert status == "unavailable"
        assert missing == "some_fake_package"


class TestDependencyBasedSkillExclusion:
    def test_skill_with_missing_dep_excluded_from_selection(self):
        index = {
            "files": SkillMeta(name="files", description="File ops", always_include=True),
            "missing_dep_skill": SkillMeta(
                name="missing_dep_skill", description="Skill with missing dep",
                keywords=["missingdep"],
                dependencies=["nonexistent_package_xyz"],
            ),
        }
        selected = select_skills("check my missingdep data", "talk", set(), index)
        assert "files" in selected
        assert "missing_dep_skill" not in selected

    def test_always_include_skill_with_missing_dep_excluded(self):
        index = {
            "broken": SkillMeta(
                name="broken", description="Broken",
                always_include=True,
                dependencies=["nonexistent_pkg_xyz"],
            ),
        }
        selected = select_skills("anything", "talk", set(), index)
        assert "broken" not in selected


class TestParseFrontmatter:
    """Tests for YAML frontmatter parsing."""

    def test_basic_fields(self, tmp_path):
        md = tmp_path / "skill.md"
        md.write_text("---\nname: test\ndescription: A test skill\n---\nBody.\n")
        result = _parse_frontmatter(md)
        assert result == {"name": "test", "description": "A test skill"}

    def test_inline_list(self, tmp_path):
        md = tmp_path / "skill.md"
        md.write_text("---\ntriggers: [foo, bar, baz]\n---\n")
        result = _parse_frontmatter(md)
        assert result["triggers"] == ["foo", "bar", "baz"]

    def test_empty_list(self, tmp_path):
        md = tmp_path / "skill.md"
        md.write_text("---\ntriggers: []\n---\n")
        result = _parse_frontmatter(md)
        assert result["triggers"] == []

    def test_boolean_true(self, tmp_path):
        md = tmp_path / "skill.md"
        md.write_text("---\nalways_include: true\n---\n")
        result = _parse_frontmatter(md)
        assert result["always_include"] is True

    def test_boolean_false(self, tmp_path):
        md = tmp_path / "skill.md"
        md.write_text("---\ncli: false\n---\n")
        result = _parse_frontmatter(md)
        assert result["cli"] is False

    def test_boolean_case_insensitive(self, tmp_path):
        md = tmp_path / "skill.md"
        md.write_text("---\nalways_include: True\ncli: FALSE\n---\n")
        result = _parse_frontmatter(md)
        assert result["always_include"] is True
        assert result["cli"] is False

    def test_json_env_specs(self, tmp_path):
        md = tmp_path / "skill.md"
        env = [{"var": "X", "from": "config", "config_path": "a.b"}]
        md.write_text(f'---\nenv: {json.dumps(env)}\n---\n')
        result = _parse_frontmatter(md)
        assert result["env"] == env

    def test_no_frontmatter(self, tmp_path):
        md = tmp_path / "skill.md"
        md.write_text("Just body content.\n")
        assert _parse_frontmatter(md) is None

    def test_missing_file(self, tmp_path):
        assert _parse_frontmatter(tmp_path / "missing.md") is None

    def test_empty_frontmatter(self, tmp_path):
        md = tmp_path / "skill.md"
        md.write_text("---\n---\nBody.\n")
        assert _parse_frontmatter(md) is None

    def test_comments_ignored(self, tmp_path):
        md = tmp_path / "skill.md"
        md.write_text("---\n# comment\nname: test\n---\n")
        result = _parse_frontmatter(md)
        assert result == {"name": "test"}


class TestEnvManifestForms:
    """`env:` loads whole or not at all, and never fails in silence (ISSUE-1411)."""

    A = '{"var":"MY_API_KEY","from":"secret","service":"my_service","key":"api_key","sensitive":true}'
    B = '{"var":"MY_API_HOST","from":"config","config_path":"nextcloud.url"}'

    def _load(self, tmp_path, env: str, *, toml: str | None = None) -> SkillMeta:
        skill_dir = tmp_path / "ops" / "my_skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "skill.md").write_text(f"---\ndescription: d\n{env}\ncli: true\n---\nbody\n")
        if toml is not None:
            (skill_dir / "skill.toml").write_text(toml)
        bundled = tmp_path / "bundled"
        bundled.mkdir()
        meta = load_skill_index(tmp_path / "ops", bundled, plugin_entry_points=[])["my_skill"]
        assert meta.cli is True, "the keys after env: were lost"
        return meta

    @pytest.mark.parametrize("env", [
        "env:\n  - {A}\n  - {B}",
        "env:\n- {A}\n- {B}",
        "env:\n  - '{A}'\n  - '{B}'",
        "env:\n  # the credential\n  - {A}\n\n  # its host\n  - {B}",
        "env: [{A},{B}]",
        '"env": [{A},{B}]',
        "Env: [{A},{B}]",
    ], ids=["indented", "flush", "quoted", "comments_between", "inline", "quoted_key", "capitalised_key"])
    def test_every_accepted_form_gives_the_same_specs(self, tmp_path, caplog, env):
        meta = self._load(tmp_path, env.replace("{A}", self.A).replace("{B}", self.B))
        assert [(s.var, s.source, s.service, s.key, s.sensitive) for s in meta.env_specs] == [
            ("MY_API_KEY", "secret", "my_service", "api_key", True),
            ("MY_API_HOST", "config", "", "", False),
        ]
        assert caplog.records == []

    MALFORMED = {
        "one_item_is_not_json": 'env:\n  - {B}\n  - {"var":"MY_API_KEY","from":"secret",oops}',
        "yaml_mapping_items": "env:\n  - var: MY_API_KEY\n    from: secret\n    sensitive: true",
        "item_over_two_lines": 'env:\n  - {B}\n  - {"var":"MY_API_KEY","from":"secret",\n     "sensitive":true}',
        "no_space_after_dash": "env:\n  - {B}\n  -{A}",
        "list_on_the_next_line": "env:\n  [{A}]",
        "list_over_many_lines": "env: [\n  {A},\n  {B}\n]",
        "unclosed": "env: [{A}",
        "inline_bad_json": 'env: [{"var": oops}]',
        "inline_names": "env: [MY_API_KEY]",
        "bare_object": "env: {A}",
        "scalar": "env: MY_API_KEY",
        "mixed": 'env: [{B},"MY_API_KEY"]',
        "misspelled_mark": 'env: [{B},{"var":"MY_API_KEY","from":"secret","sensitve":true}]',
        "mark_is_not_a_boolean": 'env: [{"var":"MY_API_KEY","from":"secret","sensitive":0}]',
        "no_var": 'env: [{"from":"secret","sensitive":true}]',
        "no_source": 'env: [{"var":"MY_API_KEY","sensitive":true}]',
        "two_entries_run_together": 'env:\n  - {"var":"MY_API_KEY","from":"user_id","sensitive":true,"var":"H","from":"user_id"}',
        "mark_given_twice": 'env: [{"var":"MY_API_KEY","from":"user_id","sensitive":true,"sensitive":false}]',
        "unknown_source": 'env: [{"var":"MY_API_KEY","from":"secrets","service":"my_service","key":"api_key"}]',
        "secret_with_no_key": 'env: [{"var":"MY_API_KEY","from":"secret","service":"my_service","sensitive":true}]',
        "given_twice": "env: [{A}]\nenv: [{B}]",
    }

    @pytest.mark.parametrize("case", sorted(MALFORMED))
    def test_a_malformed_env_is_refused_whole_and_says_so(self, tmp_path, caplog, case):
        env = self.MALFORMED[case].replace("{A}", self.A).replace("{B}", self.B)
        meta = self._load(tmp_path, env, toml='[[env]]\nvar = "OLD"\nfrom = "user_id"\n')
        assert meta.env_specs == []
        assert meta.env_refused is True
        messages = [r.getMessage() for r in caplog.records]
        assert any("my_skill" in m and "env" in m for m in messages), messages
        for text in ("MY_API", "my_service", "api_key", "nextcloud", "sensitve", "oops"):
            assert not any(text in m for m in messages), messages

    @pytest.mark.parametrize("env", ["env: []", "env:", "", "env:\n  # none yet"])
    def test_no_env_is_silent(self, tmp_path, caplog, env):
        meta = self._load(tmp_path, env)
        assert (meta.env_specs, meta.env_refused) == ([], False)
        assert caplog.records == []

    def test_a_malformed_toml_env_is_refused_too(self, tmp_path, caplog):
        toml = '[[env]]\nvar = "MY_API_KEY"\nfrom = "secret"\nsensitve = true\n'
        meta = self._load(tmp_path, "", toml=toml)
        assert (meta.env_specs, meta.env_refused) == ([], True)
        assert any("my_skill" in r.getMessage() for r in caplog.records)

    def test_an_unreadable_toml_refuses_the_env_it_may_have_held(self, tmp_path):
        assert self._load(tmp_path, "", toml="[[env]]\nvar =").env_refused is True

    @pytest.mark.parametrize("text", [
        "---\ntriggers: [{oops}]\nenv: [{A}]\n---\nbody\n",
        "\ufeff---\nenv: [{A}]\n---\nbody\n",
        "---\nenv: [{A}]\nbody\n",
    ], ids=["another_key_does_not_parse", "byte_order_mark", "unclosed"])
    def test_an_env_in_an_unreadable_skill_md_is_not_forgotten(self, tmp_path, caplog, text):
        """The skill loads from its skill.toml, which knows nothing of the marks."""
        skill_dir = tmp_path / "ops" / "my_skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "skill.md").write_text(text.replace("{A}", self.A), encoding="utf-8")
        (skill_dir / "skill.toml").write_text('description = "t"\n')
        meta = load_skill_index(tmp_path / "ops", tmp_path / "none", plugin_entry_points=[])["my_skill"]
        assert (meta.env_specs, meta.env_refused) == ([], True)
        assert any("env_refused skill=my_skill" in r.getMessage() for r in caplog.records)

    def test_a_body_with_no_frontmatter_leaves_the_toml_alone(self, tmp_path, caplog):
        skill_dir = tmp_path / "ops" / "my_skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "skill.md").write_text("# Body\n\nenv: is set in skill.toml\n")
        (skill_dir / "skill.toml").write_text('description = "t"\n[[env]]\nvar = "X"\nfrom = "user_id"\n')
        meta = load_skill_index(tmp_path / "ops", tmp_path / "none", plugin_entry_points=[])["my_skill"]
        assert ([s.var for s in meta.env_specs], meta.env_refused) == (["X"], False)
        assert caplog.records == []

    @pytest.mark.parametrize("lines, refused", [
        ("  env: [{A}]\n  admin_only: true\n  requires_capability: [devbox]", False),
        ("env: [{A}]\n admin_only: true\n requires_capability: [devbox]", True),
    ], ids=["all_indented", "stray_indent"])
    def test_the_gates_after_env_are_kept(self, tmp_path, lines, refused):
        meta = self._load(tmp_path, lines.replace("{A}", self.A))
        assert (meta.admin_only, meta.requires_capability) == (True, ["devbox"])
        assert meta.env_refused is refused

    def test_env_first_in_indented_frontmatter(self, tmp_path):
        md = tmp_path / "skill.md"
        md.write_text(f"---\n  env: [{self.A}]\n  admin_only: true\n---\n")
        assert _parse_frontmatter(md) == {"env": [json.loads(self.A)], "admin_only": True}

    def test_the_field_list_is_the_dataclass(self):
        import dataclasses

        from istota.lib import skill_module
        from istota.skills._types import EnvSpec

        fields = {f.name for f in dataclasses.fields(EnvSpec)} - {"source"} | {"from"}
        assert fields == skill_module.ENV_SPEC_FIELDS
        assert skill_module.ENV_SPEC_BOOLEANS == {
            f.name for f in dataclasses.fields(EnvSpec) if f.type in (bool, "bool")
        }

    def test_no_bundled_env_is_refused(self, tmp_path, caplog):
        index = load_skill_index(tmp_path, plugin_entry_points=[])
        assert [n for n, m in index.items() if m.env_refused] == []
        assert caplog.records == []

    def test_a_block_list_goes_on_past_a_comment(self, tmp_path):
        """`requires_capability` is a gate: a name lost here would open it."""
        md = tmp_path / "skill.md"
        md.write_text("---\nrequires_capability:\n  - browser\n\n  # and\n  - devbox\ncli: true\n---\n")
        assert _parse_frontmatter(md) == {"requires_capability": ["browser", "devbox"], "cli": True}


class TestUntrustedInputCompanion:
    """The untrusted_input skill loads alongside skills that ingest external content.

    This is the trust-boundary doc paired with `sensitive_actions`: the latter
    governs outbound actions, this one governs how inbound content should be
    read. Wiring is via `companion_skills` on each ingest-shaped skill so it
    only loads when there's actual untrusted input in the task.
    """

    def _bundled_index(self) -> dict[str, SkillMeta]:
        """Load the real bundled skill index (no isolation) to test wiring."""
        bundled_dir = Path(__file__).parent.parent / "src" / "istota" / "skills"
        return load_skill_index(bundled_dir, bundled_dir=bundled_dir)

    def test_untrusted_input_skill_exists(self):
        index = self._bundled_index()
        assert "untrusted_input" in index

    def test_untrusted_input_is_doc_only(self):
        index = self._bundled_index()
        meta = index["untrusted_input"]
        assert meta.cli is False
        assert meta.always_include is False  # source-scoped via companions

    def test_email_lists_untrusted_input_as_companion(self):
        index = self._bundled_index()
        assert "untrusted_input" in index["email"].companion_skills

    def test_browse_lists_untrusted_input_as_companion(self):
        index = self._bundled_index()
        assert "untrusted_input" in index["browse"].companion_skills

    def test_calendar_lists_untrusted_input_as_companion(self):
        index = self._bundled_index()
        assert "untrusted_input" in index["calendar"].companion_skills

    def test_whisper_lists_untrusted_input_as_companion(self):
        index = self._bundled_index()
        assert "untrusted_input" in index["whisper"].companion_skills

    def test_feeds_lists_untrusted_input_as_companion(self):
        index = self._bundled_index()
        assert "untrusted_input" in index["feeds"].companion_skills

    def test_bookmarks_lists_untrusted_input_as_companion(self):
        index = self._bundled_index()
        assert "untrusted_input" in index["bookmarks"].companion_skills

    def test_transcribe_lists_untrusted_input_as_companion(self):
        # transcribe also keeps its prior companion (notes); both should remain
        index = self._bundled_index()
        assert "untrusted_input" in index["transcribe"].companion_skills
        assert "notes" in index["transcribe"].companion_skills

    def test_browse_companion_resolves_untrusted_input(self):
        # browse is no longer keyword-selected, but its companion relationship
        # is intact: expanding its companions yields untrusted_input.
        index = self._bundled_index()
        companions = expand_companions(["browse"], index)
        assert "untrusted_input" in companions

    @pytest.mark.ml
    def test_ingest_skill_via_attachment_pulls_in_untrusted_input(self):
        # whisper selects on an audio attachment (a retained file_type selector)
        # and pulls its untrusted_input companion in eagerly.
        #
        # `ml`, because this goes through the selection path rather than the
        # index: `_check_dependencies` really imports `faster_whisper`, so
        # without the `whisper` extra the skill drops out of the result and the
        # assertion below fails for a reason that has nothing to do with the
        # companion wiring. The wiring itself is covered at index level by
        # `test_whisper_lists_untrusted_input_as_companion` above, and the same
        # eager-companion selection path is covered without a heavy dependency
        # by `test_ingest_skill_via_extension_pulls_in_untrusted_input`.
        index = self._bundled_index()
        result = select_skills(
            "", "talk", set(), index,
            attachments=["/path/to/memo.mp3"],
        )
        assert "whisper" in result
        assert "untrusted_input" in result

    def test_ingest_skill_via_extension_pulls_in_untrusted_input(self):
        # The same path as the test above, through transcribe instead of
        # whisper, so the default suite still covers eager companion expansion
        # off a file_type selector. transcribe's dependency (pytesseract) is in
        # the light `transcribe` extra, so this holds on a lean install.
        index = self._bundled_index()
        result = select_skills(
            "", "talk", set(), index,
            attachments=["/path/to/receipt.png"],
        )
        assert "transcribe" in result
        assert "untrusted_input" in result

    def test_no_ingest_skill_no_untrusted_input(self):
        # A plain Talk task with no ingest skill selected should not load it.
        index = self._bundled_index()
        result = select_skills(
            "what's 2 + 2", "talk", set(), index,
        )
        assert "untrusted_input" not in result


class TestExperimentalSkillGating:
    """Skills marked ``experimental=true`` are filtered out of select_skills
    unless the matching ``skill_<name>`` flag is enabled."""

    def _index(self) -> dict[str, SkillMeta]:
        return {
            "core": SkillMeta(
                name="core",
                description="Always loaded",
                always_include=True,
            ),
            "wild": SkillMeta(
                name="wild",
                description="Experimental",
                source_types=["talk"],
                experimental=True,
            ),
            "normal": SkillMeta(
                name="normal",
                description="Normal source-type skill",
                source_types=["talk"],
            ),
        }

    def test_experimental_hidden_when_flag_off(self):
        result = select_skills(
            "do a wild thing", "talk", set(), self._index(),
        )
        assert "wild" not in result
        assert "normal" in result
        assert "core" in result

    def test_experimental_visible_when_flag_on(self):
        result = select_skills(
            "do a wild thing", "talk", set(), self._index(),
            enabled_experimental_features=frozenset({"skill_wild"}),
        )
        assert "wild" in result
        assert "normal" in result

    def test_sticky_experimental_blocked(self):
        result = select_skills(
            "neutral prompt", "talk", set(), self._index(),
            sticky_skills={"wild"},
        )
        assert "wild" not in result

    def test_sticky_experimental_allowed_with_flag(self):
        result = select_skills(
            "neutral prompt", "talk", set(), self._index(),
            sticky_skills={"wild"},
            enabled_experimental_features=frozenset({"skill_wild"}),
        )
        assert "wild" in result

    def test_companion_experimental_blocked(self):
        index = self._index()
        # Make 'normal' a companion-puller for 'wild'
        index["normal"] = SkillMeta(
            name="normal",
            description="Pulls wild in",
            source_types=["talk"],
            companion_skills=["wild"],
        )
        result = select_skills(
            "thing", "talk", set(), index,
        )
        assert "normal" in result
        # Wild stays hidden — gating fires even on companion path
        assert "wild" not in result

    def test_load_skill_index_parses_experimental_frontmatter(self, tmp_path):
        skill = _write_skill_md(
            tmp_path / "skills", "exp", {
                "name": "exp",
                "description": "Experimental skill",
                "experimental": True,
            },
        )
        del skill  # quiet linter
        index = load_skill_index(
            tmp_path / "skills", bundled_dir=_empty_bundled(tmp_path),
        )
        assert "exp" in index
        assert index["exp"].experimental is True


class TestEligibleSkillNames:
    """The shared eligibility filter backing the progressive-disclosure
    catalogue index (and formerly the Pass-2 manifest)."""

    def _make_index(self) -> dict[str, SkillMeta]:
        return {
            "files": SkillMeta(name="files", description="File ops", always_include=True),
            "developer": SkillMeta(name="developer", description="Git", keywords=["git"]),
            "email": SkillMeta(name="email", description="Mail", keywords=["mail"]),
            "tasks": SkillMeta(name="tasks", description="Subtasks", admin_only=True),
            "broken": SkillMeta(
                name="broken", description="Broken", dependencies=["nonexistent_pkg_xyz"]
            ),
            "labrat": SkillMeta(name="labrat", description="Experimental", experimental=True),
        }

    def test_includes_plain_unselected_skill(self):
        names = eligible_skill_names(self._make_index(), exclude=set())
        assert "developer" in names
        assert "email" in names

    def test_excludes_already_selected(self):
        names = eligible_skill_names(self._make_index(), exclude={"email"})
        assert "email" not in names
        assert "developer" in names

    def test_excludes_always_include(self):
        names = eligible_skill_names(self._make_index(), exclude=set())
        assert "files" not in names

    def test_excludes_disabled(self):
        names = eligible_skill_names(
            self._make_index(), exclude=set(), disabled_skills={"developer"}
        )
        assert "developer" not in names

    def test_excludes_admin_only_for_non_admin(self):
        names = eligible_skill_names(self._make_index(), exclude=set(), is_admin=False)
        assert "tasks" not in names
        names_admin = eligible_skill_names(self._make_index(), exclude=set(), is_admin=True)
        assert "tasks" in names_admin

    def test_excludes_missing_deps(self):
        names = eligible_skill_names(self._make_index(), exclude=set())
        assert "broken" not in names

    def test_excludes_experimental_unless_flagged(self):
        names = eligible_skill_names(self._make_index(), exclude=set())
        assert "labrat" not in names
        flagged = eligible_skill_names(
            self._make_index(), exclude=set(),
            enabled_experimental_features=frozenset({"skill_labrat"}),
        )
        assert "labrat" in flagged

    def test_resource_gated_skill_still_eligible(self):
        # Doc-only resource_types skills (notes/spec/todos) have sensible
        # defaults, so the catalogue surfaces them regardless of declared
        # resources — there is deliberately no resource gate here.
        index = self._make_index()
        index["notes"] = SkillMeta(
            name="notes", description="Notes", keywords=["note"],
            resource_types=["notes_folder"],
        )
        names = eligible_skill_names(index, exclude=set())
        assert "notes" in names

    def test_sorted(self):
        names = eligible_skill_names(self._make_index(), exclude=set())
        assert names == sorted(names)


class TestBundledDocSkillsNoResourceGate:
    """The doc-only convention skills (notes/spec/todos) dropped resource_types.
    Under the single-axis model they're menu-only: never eager-selected by a
    keyword prompt, but always surfaced in the on-demand catalogue. Guards
    against a regression that re-adds the resource gate."""

    def _real_index(self):
        # skills_dir nonexistent → loader uses the real bundled directory.
        return load_skill_index(Path("/nonexistent-ops-skills-dir"))

    def test_no_bundled_skill_declares_resource_types(self):
        index = self._real_index()
        offenders = {n: m.resource_types for n, m in index.items() if m.resource_types}
        assert offenders == {}, f"unexpected resource_types holdouts: {offenders}"

    def test_notes_not_eager_selected_but_in_menu(self):
        index = self._real_index()
        result = select_skills("save this as a note in markdown", "talk", set(), index)
        assert "notes" not in result
        assert "notes" in eligible_skill_names(index, exclude=set())

    def test_todos_not_eager_selected_but_in_menu(self):
        index = self._real_index()
        result = select_skills("add a todo to my checklist", "talk", set(), index)
        assert "todos" not in result
        assert "todos" in eligible_skill_names(index, exclude=set())

    def test_spec_in_menu(self):
        index = self._real_index()
        result = select_skills("write a spec for the new feature", "talk", set(), index)
        assert "spec" not in result
        assert "spec" in eligible_skill_names(index, exclude=set())


class TestFrontmatterParsing:
    """Tests for YAML frontmatter in skill.md files."""

    def _make_skill_dir(self, tmp_path, name, toml_content, md_content):
        bundled = tmp_path / "bundled"
        skill_dir = bundled / name
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "skill.toml").write_text(toml_content)
        (skill_dir / "skill.md").write_text(md_content)
        return bundled

    def test_frontmatter_triggers_override_toml_keywords(self, tmp_path):
        bundled = self._make_skill_dir(
            tmp_path, "developer",
            toml_content='keywords = ["old_keyword"]\n',
            md_content=(
                "---\n"
                "name: developer\n"
                "triggers: [git, fix bug, patch, code change]\n"
                "description: Git workflows and code changes\n"
                "---\n"
                "\n"
                "# Developer\n\nInstructions here.\n"
            ),
        )
        config_skills = tmp_path / "config_skills"
        config_skills.mkdir()
        index = load_skill_index(config_skills, bundled_dir=bundled)
        assert "developer" in index
        assert index["developer"].keywords == ["git", "fix bug", "patch", "code change"]
        assert "old_keyword" not in index["developer"].keywords

    def test_frontmatter_description_overrides_toml(self, tmp_path):
        bundled = self._make_skill_dir(
            tmp_path, "developer",
            toml_content='description = "Old description"\n',
            md_content=(
                "---\n"
                "name: developer\n"
                "triggers: [git]\n"
                "description: New description from frontmatter\n"
                "---\n"
                "\n"
                "# Developer\n"
            ),
        )
        config_skills = tmp_path / "config_skills"
        config_skills.mkdir()
        index = load_skill_index(config_skills, bundled_dir=bundled)
        assert index["developer"].description == "New description from frontmatter"

    def test_no_frontmatter_falls_back_to_toml(self, tmp_path):
        bundled = self._make_skill_dir(
            tmp_path, "email",
            toml_content='description = "Email ops"\nkeywords = ["email", "mail"]\n',
            md_content="# Email\n\nInstructions here.\n",
        )
        config_skills = tmp_path / "config_skills"
        config_skills.mkdir()
        index = load_skill_index(config_skills, bundled_dir=bundled)
        assert index["email"].description == "Email ops"
        assert index["email"].keywords == ["email", "mail"]

    def test_frontmatter_stripped_from_skill_doc(self, tmp_path):
        """When loading skill docs, frontmatter should not appear in the output."""
        bundled = self._make_skill_dir(
            tmp_path, "developer",
            toml_content="",
            md_content=(
                "---\n"
                "name: developer\n"
                "triggers: [git]\n"
                "description: Git workflows\n"
                "---\n"
                "\n"
                "# Developer\n\nDo git things.\n"
            ),
        )
        config_skills = tmp_path / "config_skills"
        config_skills.mkdir()
        index = load_skill_index(config_skills, bundled_dir=bundled)
        result = load_skills(config_skills, ["developer"], skill_index=index, bundled_dir=bundled)
        assert "triggers:" not in result
        assert "Do git things." in result

    def test_partial_frontmatter_only_overrides_present_fields(self, tmp_path):
        """Frontmatter with only triggers should override keywords but keep toml description."""
        bundled = self._make_skill_dir(
            tmp_path, "calendar",
            toml_content='description = "CalDAV operations"\nkeywords = ["calendar"]\n',
            md_content=(
                "---\n"
                "triggers: [calendar, event, meeting, appointment]\n"
                "---\n"
                "\n"
                "# Calendar\n"
            ),
        )
        config_skills = tmp_path / "config_skills"
        config_skills.mkdir()
        index = load_skill_index(config_skills, bundled_dir=bundled)
        assert index["calendar"].keywords == ["calendar", "event", "meeting", "appointment"]
        assert index["calendar"].description == "CalDAV operations"  # from toml

    def test_frontmatter_with_invalid_yaml_ignored(self, tmp_path):
        """If YAML frontmatter is malformed, fall back to toml values."""
        bundled = self._make_skill_dir(
            tmp_path, "email",
            toml_content='description = "Email"\nkeywords = ["email"]\n',
            md_content=(
                "---\n"
                "triggers: [unclosed bracket\n"
                "---\n"
                "\n"
                "# Email\n"
            ),
        )
        config_skills = tmp_path / "config_skills"
        config_skills.mkdir()
        index = load_skill_index(config_skills, bundled_dir=bundled)
        # Should fall back gracefully
        assert index["email"].keywords == ["email"]
        assert index["email"].description == "Email"


class TestExpandCompanions:
    """Gate-filtered, one-level companion resolution shared by select_skills
    (eager-companion expansion) and the `skills show` CLI (pull-time)."""

    def _index(self) -> dict[str, SkillMeta]:
        return {
            "ingest": SkillMeta(
                name="ingest",
                description="Ingest skill",
                companion_skills=["untrusted", "admin_helper", "labrat", "deep"],
            ),
            "untrusted": SkillMeta(name="untrusted", description="Safety doc"),
            "admin_helper": SkillMeta(
                name="admin_helper", description="Admin only", admin_only=True,
            ),
            "labrat": SkillMeta(
                name="labrat", description="Experimental", experimental=True,
            ),
            "deep": SkillMeta(
                name="deep", description="Needs a dep",
                dependencies=["nonexistent_pkg_xyz"],
            ),
            "other": SkillMeta(
                name="other", description="Pulls untrusted too",
                companion_skills=["untrusted"],
            ),
        }

    def test_one_level_resolution(self):
        result = expand_companions(["ingest"], self._index())
        assert "untrusted" in result

    def test_excludes_names_already_in_input(self):
        # untrusted is itself in the input set → not re-added.
        result = expand_companions(["ingest", "untrusted"], self._index())
        assert "untrusted" not in result

    def test_dedup_across_multiple_pullers(self):
        # Both 'ingest' and 'other' declare 'untrusted' as a companion.
        result = expand_companions(["ingest", "other"], self._index())
        assert result.count("untrusted") == 1

    def test_drops_admin_only_for_non_admin(self):
        result = expand_companions(["ingest"], self._index(), is_admin=False)
        assert "admin_helper" not in result
        result_admin = expand_companions(["ingest"], self._index(), is_admin=True)
        assert "admin_helper" in result_admin

    def test_drops_experimental_unless_flagged(self):
        result = expand_companions(["ingest"], self._index())
        assert "labrat" not in result
        flagged = expand_companions(
            ["ingest"], self._index(),
            enabled_experimental_features=frozenset({"skill_labrat"}),
        )
        assert "labrat" in flagged

    def test_drops_disabled(self):
        result = expand_companions(
            ["ingest"], self._index(), disabled_skills={"untrusted"},
        )
        assert "untrusted" not in result

    def test_drops_missing_deps(self):
        result = expand_companions(["ingest"], self._index())
        assert "deep" not in result

    def test_companion_not_in_index_logged_and_skipped(self, caplog):
        import logging
        index = {
            "ingest": SkillMeta(
                name="ingest", description="Ingest",
                companion_skills=["ghost"],
            ),
        }
        with caplog.at_level(logging.WARNING, logger="istota.skills_loader"):
            result = expand_companions(["ingest"], index)
        assert result == []
        assert any("ghost" in r.message for r in caplog.records)

    def test_name_not_in_index_ignored(self):
        # A name with no entry in the index contributes no companions.
        result = expand_companions(["nonexistent"], self._index())
        assert result == []


class TestFormatCliSkills:
    def _index(self) -> dict[str, SkillMeta]:
        return {
            "kv": SkillMeta(name="kv", description="Key-value store", cli=True),
            "notes": SkillMeta(name="notes", description="Notes"),
            "tasks": SkillMeta(
                name="tasks", description="Task state", cli=True, admin_only=True,
            ),
        }

    def test_lists_cli_skills_only(self):
        text = format_cli_skills(self._index(), is_admin=True, disabled_skills=set())
        assert "istota-skill kv" in text
        assert "istota-skill notes" not in text

    def test_admin_only_cli_skill_hidden_from_non_admin(self):
        # `admin_only` gates eager selection, companion expansion and the menu,
        # but this list is built straight off `meta.cli` — so without the gate
        # an admin-only CLI is advertised in every non-admin's prompt, and the
        # skill proxy's allowed_skills (every cli:true skill) would run it.
        text = format_cli_skills(self._index(), is_admin=False, disabled_skills=set())
        assert "istota-skill tasks" not in text
        assert "istota-skill kv" in text

    def test_admin_sees_admin_only_cli_skill(self):
        text = format_cli_skills(self._index(), is_admin=True, disabled_skills=set())
        assert "istota-skill tasks" in text

    def test_empty_when_no_visible_cli_skills(self):
        index = {
            "tasks": SkillMeta(
                name="tasks", description="Task state", cli=True, admin_only=True,
            ),
        }
        assert format_cli_skills(index, is_admin=False, disabled_skills=set()) == ""

    def test_a_disabled_cli_skill_is_not_advertised(self):
        """ISSUE-513: the list applies the gate the on-demand menu applies.

        `effective_disabled_skills` unions the capability gate, the
        instance-wide `disabled_skills` and the user's own, so a skill the menu
        omits is omitted here too and the two sections of one prompt agree.
        """
        text = format_cli_skills(
            self._index(), is_admin=True, disabled_skills={"kv"},
        )
        assert "istota-skill kv" not in text
        assert "istota-skill tasks" in text

    def test_disabled_and_admin_only_compose(self):
        text = format_cli_skills(
            self._index(), is_admin=False, disabled_skills={"kv"},
        )
        assert text == ""

    def test_disabled_skills_is_required(self):
        """Keyword-only with no default, for `is_admin`'s reason.

        A caller that forgot it would silently advertise every gated CLI again,
        which is the defect ISSUE-513 closed. A TypeError makes that
        unreachable rather than merely discouraged.
        """
        with pytest.raises(TypeError):
            format_cli_skills(self._index(), is_admin=True)


class TestAdvertisedCliSkills:
    """The one derivation behind both the CLI list and the `Room:` clause."""

    def _index(self) -> dict[str, SkillMeta]:
        return {
            "kv": SkillMeta(name="kv", description="Key-value store", cli=True),
            "notes": SkillMeta(name="notes", description="Notes"),
            "rooms": SkillMeta(name="rooms", description="Rooms", cli=True),
            "tasks": SkillMeta(
                name="tasks", description="Task state", cli=True, admin_only=True,
            ),
        }

    def test_sorted_and_cli_only(self):
        assert advertised_cli_skills(
            self._index(), is_admin=True, disabled_skills=set(),
        ) == ["kv", "rooms", "tasks"]

    def test_applies_all_three_gates(self):
        assert advertised_cli_skills(
            self._index(), is_admin=False, disabled_skills={"kv"},
        ) == ["rooms"]

    def test_format_renders_exactly_this_set(self):
        """The renderer may not carry a filter of its own.

        Two filters drift; one derivation cannot. A name in the text that is
        not in the set, or the reverse, is the shape ISSUE-513 was.
        """
        index = self._index()
        for is_admin in (True, False):
            for disabled in (set(), {"kv"}, {"kv", "rooms", "tasks"}):
                names = advertised_cli_skills(
                    index, is_admin=is_admin, disabled_skills=disabled,
                )
                text = format_cli_skills(
                    index, is_admin=is_admin, disabled_skills=disabled,
                )
                for name in index:
                    assert (f"istota-skill {name}`" in text) == (name in names)



class TestOpenOverlayDir:
    """The containment gate the search reindex now walks through.

    `contained_overlay_dir` answers by comparing resolved paths, which stops
    being true the moment anything moves; this answers by holding the directory
    open, so there is nothing left to re-resolve. Every property below was
    stated in its docstring and held by nothing before these tests.
    """

    @staticmethod
    def _lowest_free_fd():
        fd = os.open(os.devnull, os.O_RDONLY)
        os.close(fd)
        return fd

    @staticmethod
    def _tree(tmp_path):
        d = tmp_path / "root" / "bot" / "config" / "skills"
        d.mkdir(parents=True)
        (d / "developer.md").write_text("- a rule\n")
        return tmp_path / "root"

    def test_it_opens_the_directory_that_is_there(self, tmp_path):
        from istota.skills._loader import open_overlay_dir

        root = self._tree(tmp_path)
        fd = open_overlay_dir(root, "bot", "config", "skills")
        assert fd is not None
        try:
            assert sorted(e.name for e in os.scandir(fd)) == ["developer.md"]
        finally:
            os.close(fd)

    @pytest.mark.parametrize("depth", ["bot", "config", "skills"])
    def test_a_symlink_at_any_component_is_refused(self, tmp_path, depth):
        """`O_NOFOLLOW` covers the last component of one `open`, so the walk
        has to take one component at a time or an ancestor link is followed."""
        from istota.skills._loader import open_overlay_dir

        root = self._tree(tmp_path)
        elsewhere = tmp_path / "elsewhere"
        (elsewhere / "config" / "skills").mkdir(parents=True)
        victim = {"bot": root / "bot",
                  "config": root / "bot" / "config",
                  "skills": root / "bot" / "config" / "skills"}[depth]
        target = {"bot": elsewhere,
                  "config": elsewhere / "config",
                  "skills": elsewhere / "config" / "skills"}[depth]
        shutil.rmtree(victim)
        victim.symlink_to(target, target_is_directory=True)

        assert open_overlay_dir(root, "bot", "config", "skills") is None

    def test_the_root_itself_may_be_a_symlink(self, tmp_path):
        """Deliberate: the root is composed by the daemon out of its own
        config, and the mount is reached through a link on some hosts."""
        from istota.skills._loader import open_overlay_dir

        root = self._tree(tmp_path)
        link = tmp_path / "link-root"
        link.symlink_to(root, target_is_directory=True)
        fd = open_overlay_dir(link, "bot", "config", "skills")
        assert fd is not None
        os.close(fd)

    def test_a_missing_or_non_directory_component_is_refused(self, tmp_path):
        from istota.skills._loader import open_overlay_dir

        root = self._tree(tmp_path)
        assert open_overlay_dir(root, "bot", "nope", "skills") is None
        assert open_overlay_dir(tmp_path / "gone", "bot") is None
        (root / "bot" / "file").write_text("x")
        assert open_overlay_dir(root, "bot", "file") is None

    @pytest.mark.parametrize("part", ["a/b", "a\0b", ".", "..", ""])
    def test_a_component_that_is_not_one_plain_name_is_refused(
        self, tmp_path, part
    ):
        """A `/` would have its interior walked by a single `open`, where
        `O_NOFOLLOW` reaches only the last component; `.`/`..` climb; and a NUL
        makes `os.open` raise `ValueError`, which is not an `OSError` and so
        escaped the guard carrying an fd with it."""
        from istota.skills._loader import open_overlay_dir

        root = self._tree(tmp_path)
        assert open_overlay_dir(root, part) is None

    def test_no_path_leaks_a_descriptor(self, tmp_path):
        """It runs in a long-lived daemon, once per user per reindex."""
        from istota.skills._loader import open_overlay_dir

        root = self._tree(tmp_path)
        cases = [
            ("bot", "config", "skills"),
            ("bot", "nope", "skills"),
            ("a/b",), ("a\0b",), ("..",),
        ]
        before = self._lowest_free_fd()
        for _ in range(50):
            for parts in cases:
                fd = open_overlay_dir(root, *parts)
                if fd is not None:
                    os.close(fd)
        assert self._lowest_free_fd() == before


class TestInspectOverlay:
    """The one predicate two reporting surfaces share.

    `skills overlays` and `doctor config.skill_overlays` ask the same question of
    the same directory, and the failure this guards is that they drift: one
    says a file binds while the prompt does not contain it. Every gate below is
    the loader's own, so a change to what loads changes both answers at once.
    """

    KNOWN = {"developer": object(), "notes": object(), "sensitive_actions": object()}

    def _write(self, tmp_path, name, text):
        d = tmp_path / "skills"
        d.mkdir(exist_ok=True)
        p = d / name
        p.write_text(text)
        return p

    def test_a_plain_overlay_binds(self, tmp_path):
        p = self._write(tmp_path, "developer.md", "- one rule\n- two\n")
        found = inspect_overlay(p, known_skills=self.KNOWN)
        assert found.binds
        assert found.reason is None
        assert found.skill == "developer"
        assert found.lines == 2
        assert found.first_line == "- one rule"
        assert found.size == len("- one rule\n- two\n")
        assert found.warnings == ()

    def test_an_unknown_name_does_not_bind(self, tmp_path):
        p = self._write(tmp_path, "develper.md", "- a rule\n")
        found = inspect_overlay(p, known_skills=self.KNOWN)
        assert found.binds is False
        assert found.reason == "unknown_skill"

    def test_an_unknown_name_is_never_opened(self, tmp_path, monkeypatch):
        """The name is caller-supplied and the directory is model-writable, so
        a file the gate has already rejected must not also be read to the cap.
        `doctor` walks every user's directory on the daemon's start-up path
        with a 1 MiB ceiling per file (ISSUE-341 item 2)."""
        from istota.skills import _loader

        calls = []
        real = _loader.read_overlay_bytes
        monkeypatch.setattr(
            _loader, "read_overlay_bytes",
            lambda path, **kw: (calls.append(path), real(path, **kw))[1],
        )

        rejected = self._write(tmp_path, "develper.md", "- a rule\n")
        found = inspect_overlay(rejected, known_skills=self.KNOWN)
        assert found.reason == "unknown_skill"
        assert calls == []
        # Nothing was read, so nothing may be described.
        assert found.size is None
        assert found.lines is None
        assert found.first_line is None
        assert found.warnings == ()

        # Control: a name the gate accepts is still read.
        accepted = self._write(tmp_path, "developer.md", "- a rule\n")
        assert inspect_overlay(accepted, known_skills=self.KNOWN).binds
        assert calls == [accepted]

    def test_a_denylisted_skill_does_not_bind(self, tmp_path):
        p = self._write(tmp_path, "sensitive_actions.md", "- a rule\n")
        found = inspect_overlay(p, known_skills=self.KNOWN)
        assert found.binds is False
        assert found.reason == "denylisted"

    def test_a_disabled_skill_does_not_bind_when_the_caller_asks(self, tmp_path):
        p = self._write(tmp_path, "notes.md", "- a rule\n")
        assert inspect_overlay(p, known_skills=self.KNOWN).binds is True
        found = inspect_overlay(p, known_skills=self.KNOWN, disabled_skills={"notes"})
        assert found.binds is False
        assert found.reason == "skill_disabled"

    def test_a_frontmatter_only_file_reads_as_empty_not_as_two_lines(self, tmp_path):
        """The gate is the loader's `overlay_effective_body`, not `.strip()`."""
        p = self._write(tmp_path, "developer.md", "---\ncreated: 2026-08-28\n---\n")
        found = inspect_overlay(p, known_skills=self.KNOWN)
        assert found.binds is False
        assert found.reason == "empty"
        assert found.lines == 0

    def test_a_symlink_is_refused_and_its_target_is_never_read(self, tmp_path):
        secret = tmp_path / "credentials.json"
        secret.write_text("- TOP SECRET TOKEN\n")
        d = tmp_path / "skills"
        d.mkdir()
        p = d / "developer.md"
        p.symlink_to(secret)

        found = inspect_overlay(p, known_skills=self.KNOWN)
        assert found.binds is False
        assert found.reason == "overlay_is_a_symlink"
        assert found.lines is None
        assert found.first_line is None

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no mkfifo on this platform")
    def test_a_fifo_is_refused_without_blocking(self, tmp_path):
        """A FIFO with no writer blocks `open(2)` forever. Both callers run
        somewhere no timeout covers — prompt assembly before the brain request
        exists, and doctor on the daemon's start-up path."""
        d = tmp_path / "skills"
        d.mkdir()
        p = d / "developer.md"
        os.mkfifo(p)

        found = inspect_overlay(p, known_skills=self.KNOWN)
        assert found.binds is False
        assert found.reason == "overlay_not_a_regular_file"

    def test_over_the_loading_cap_does_not_bind(self, tmp_path):
        p = self._write(
            tmp_path, "developer.md", "- x\n" * (OVERLAY_MAX_BYTES // 4 + 4)
        )
        assert p.stat().st_size > OVERLAY_MAX_BYTES
        found = inspect_overlay(
            p, known_skills=self.KNOWN, max_read_bytes=OVERLAY_READ_CAP_BYTES
        )
        assert found.binds is False
        assert found.reason == "over_cap"

    def test_past_the_read_ceiling_it_is_not_even_read(self, tmp_path):
        p = self._write(tmp_path, "developer.md", "- x\n" * 300)
        found = inspect_overlay(p, known_skills=self.KNOWN, max_read_bytes=64)
        assert found.reason == "overlay_unreadably_large"
        assert found.lines is None
        assert found.size == p.stat().st_size

    def test_over_the_guidance_binds_but_warns(self, tmp_path):
        p = self._write(
            tmp_path, "developer.md", "- x\n" * (OVERLAY_WARN_BYTES // 4 + 4)
        )
        found = inspect_overlay(
            p, known_skills=self.KNOWN, max_read_bytes=OVERLAY_READ_CAP_BYTES
        )
        assert found.binds is True
        assert "over_warn_bytes" in found.warnings

    @pytest.mark.parametrize(
        "body",
        [
            "## Escapes the section\n- a rule\n",
            "# Escapes harder\n- a rule\n",
            "   ## indented but still a heading\n",
            "My Rules\n---\n- a rule\n",
            "**My Rules**\n---\n- a rule\n",
        ],
    )
    def test_a_shallow_heading_binds_but_warns(self, tmp_path, body):
        p = self._write(tmp_path, "developer.md", body)
        found = inspect_overlay(p, known_skills=self.KNOWN)
        assert found.binds is True
        assert "shallow_heading" in found.warnings

    def test_a_heading_inside_a_closed_fence_is_not_warned_about(self, tmp_path):
        """The warning is the demotion's own answer, so it knows about fences —
        an overlay for the notes skill quite plausibly carries a template."""
        p = self._write(
            tmp_path, "notes.md", "- Use this template:\n\n```\n## Heading\n```\n"
        )
        found = inspect_overlay(p, known_skills=self.KNOWN)
        assert found.binds is True
        assert found.warnings == ()

    def test_non_utf8_does_not_bind(self, tmp_path):
        d = tmp_path / "skills"
        d.mkdir()
        p = d / "developer.md"
        p.write_bytes(b"- caf\xff\xfe\n")
        found = inspect_overlay(p, known_skills=self.KNOWN)
        assert found.binds is False
        assert found.reason == "overlay_not_utf8"

    def test_an_absent_file_reads_as_empty_rather_than_as_a_refusal(self, tmp_path):
        """A reporting surface learns from absence that there is no overlay,
        so a missing path must not come back as a read failure."""
        d = tmp_path / "skills"
        d.mkdir()
        found = inspect_overlay(d / "developer.md", known_skills=self.KNOWN)
        assert found.reason == "empty"

    def test_the_name_gate_does_not_short_circuit_the_read_hardening(self, tmp_path):
        """An unknown name is still a planted path. The reason reported first is
        the name, but nothing about the file's bytes reaches the caller."""
        secret = tmp_path / "credentials.json"
        secret.write_text("- TOP SECRET TOKEN\n")
        d = tmp_path / "skills"
        d.mkdir()
        (d / "develper.md").symlink_to(secret)

        found = inspect_overlay(d / "develper.md", known_skills=self.KNOWN)
        assert found.reason == "unknown_skill"
        assert found.first_line is None


class TestReadOverlayHead:
    def test_head_is_opt_in_and_bounded(self, tmp_path):
        from istota.skills._loader import read_overlay_bytes, OVERLAY_UNREADABLY_LARGE
        path = tmp_path / "large.py"
        path.write_bytes(b"# Description\n" + b"x" * 100)
        assert read_overlay_bytes(path, max_bytes=14)[1] == OVERLAY_UNREADABLY_LARGE
        assert read_overlay_bytes(path, max_bytes=14, head_only=True) == (b"# Description\n", None, 114)

    @pytest.mark.parametrize("kind", ["symlink", "fifo", "directory"])
    def test_head_refuses_non_regular_files(self, tmp_path, kind):
        from istota.skills._loader import read_overlay_bytes
        target = tmp_path / "target"
        target.write_bytes(b"private")
        path = tmp_path / "file"
        if kind == "symlink":
            path.symlink_to(target)
        elif kind == "fifo":
            os.mkfifo(path)
        else:
            path.mkdir()
        data, refusal, _ = read_overlay_bytes(path, head_only=True)
        assert data is None
        assert refusal is not None
