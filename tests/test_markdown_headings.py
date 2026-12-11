"""The shared heading demotion. The overlay cases live in test_skills_loader.py."""

import pytest

from istota.lib.markdown_headings import demote_headings


def _shift3(level: int) -> int:
    return min(level + 3, 6)


def test_a_shift_keeps_relative_levels_and_stops_at_six():
    text = "# Title\n## Goal\n#### Deep\n###### Deepest"
    assert demote_headings(text, _shift3) == "#### Title\n##### Goal\n###### Deep\n###### Deepest"


def test_max_level_leaves_deeper_headings_alone():
    assert demote_headings("## a\n### b", lambda _level: 4, max_level=2) == "#### a\n### b"


def test_a_closed_fence_is_a_sample_and_an_unclosed_one_is_not():
    closed = "```\n## sample\n```\n## real"
    assert demote_headings(closed, _shift3) == "```\n## sample\n```\n##### real"
    unclosed = "```\n## not a sample"
    assert demote_headings(unclosed, _shift3) == "```\n##### not a sample"


# ISSUE-1240: the line above an underline is a paragraph unless it starts
# another block. CommonMark allows a paragraph line up to three leading
# spaces, and a bold title, a code span, a hashtag or a signed number all
# start one.
@pytest.mark.parametrize("title", [
    "**My rules**",
    "`notes` setup",
    "#hashtag",
    "+1",
    "-5 degrees",
    "*emphasis* first",
    "~tilde",
    "=equals",
    "   Three spaces in",
    "|My rules|",
    "```rules```",
])
@pytest.mark.parametrize("underline, level", [("---", 2), ("===", 1)])
def test_a_paragraph_line_under_an_underline_is_a_heading(title, underline, level):
    out = demote_headings(f"{title}\n{underline}\nbody", _shift3)
    assert out == f"{'#' * (level + 3)} {title.strip()}\n{underline}\nbody"


@pytest.mark.parametrize("above", [
    "- item",
    "* item",
    "+ item",
    "1. item",
    "1) item",
    "> quote",
    "* * *",
    "***",
    "~~~",
    "    indented code",
    "\tindented code",
])
def test_a_block_start_under_a_rule_is_left_alone(above):
    """The controls: each of these makes the pair a block plus a rule."""
    text = f"{above}\n---\nbody"
    assert demote_headings(text, _shift3) == text


def test_an_indented_line_continues_the_paragraph_above_it():
    """Four spaces cannot interrupt a paragraph, so the pair still ends in a
    heading; on its own after a blank line the same line is code."""
    out = demote_headings("My\n    rules\n---", _shift3)
    assert out == "My\n##### rules\n---"


@pytest.mark.parametrize("item", ["2) second", "7. seventh", "*", "1."])
def test_a_list_item_that_cannot_interrupt_a_paragraph_continues_it(item):
    """CommonMark: an empty item, or an ordered one not starting at 1,
    cannot interrupt a paragraph, so it is still the heading's text."""
    out = demote_headings(f"Title\n{item}\n===", _shift3)
    assert out == f"Title\n#### {item}\n==="


def test_an_underline_already_used_is_not_a_paragraph():
    text = "Title\n===\n---"
    assert demote_headings(text, _shift3) == "#### Title\n===\n---"


def test_a_line_after_a_closed_fence_is_not_continued_by_it():
    text = "```\nsample\n```\n---"
    assert demote_headings(text, _shift3) == text


@pytest.mark.parametrize("ending", ["\r\n", "\r"])
def test_every_line_ending_counts_and_survives(ending):
    """A file saved with CRLF or bare CR endings is still lines, and the
    endings come back as they were."""
    text = ending.join(["My rules", "---", "x", "# Escape", "body"])
    out = demote_headings(text, _shift3)
    assert out == ending.join(["##### My rules", "---", "x", "#### Escape", "body"])


def test_a_code_span_is_not_a_fence_opener():
    """A backtick fence's info string cannot hold a backtick, so this is a
    paragraph and the heading under it is not inside a sample."""
    out = demote_headings("```a```\n# Escape\n```", _shift3)
    assert out == "```a```\n#### Escape\n```"


def test_a_tilde_fence_may_carry_backticks_in_its_info_string():
    text = "~~~ `x`\n## sample\n~~~"
    assert demote_headings(text, _shift3) == text


def test_a_non_breaking_space_line_is_not_blank():
    """CommonMark counts only spaces and tabs as blank, so the paragraph
    runs on through this line to the underline."""
    out = demote_headings("Rules\n\u00a0\n===", _shift3)
    assert out == "Rules\n#### \n==="

