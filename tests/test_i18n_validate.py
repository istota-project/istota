"""The deterministic checks a translation passes before it is stored
(i18n-catalog spec, Stage 2).

Each failing case is the passing Polish translation with exactly one defect,
so a case fails for its own rule and no earlier one.
"""

from __future__ import annotations

import unicodedata

import pytest

from istota.i18n import validate
from istota.i18n.registry import Template

TEMPLATE = Template(
    id="draft.notice.test",
    english="Draft {id} for {recipients} is held. Send it with `!drafts send {id}`.\nOr open {link}.",
    protected=("!drafts send",),
)
POLISH = "Szkic {id} dla {recipients} czeka. Wyślij go przez `!drafts send {id}`.\nAlbo otwórz {link}."


def _with(old, new):
    assert old in POLISH
    return POLISH.replace(old, new, 1)


class TestPassing:
    def test_the_polish_translation_passes(self):
        assert validate.check(TEMPLATE, POLISH) is None

    def test_the_english_passes_against_itself(self):
        assert validate.check(TEMPLATE, TEMPLATE.english) is None

    def test_surrounding_whitespace_is_not_a_defect(self):
        assert validate.check(TEMPLATE, f"  {POLISH}\n") is None

    def test_the_stored_form_is_stripped_and_nfc(self):
        decomposed = unicodedata.normalize("NFD", f" {POLISH} ")
        assert decomposed != POLISH.strip()
        assert validate.check(TEMPLATE, decomposed) is None
        assert validate.clean(decomposed) == POLISH

    def test_every_failure_code_has_a_message(self):
        assert set(validate.MESSAGES) == set(validate.FAILURES)
        assert set(validate.CHECKS) <= set(validate.FAILURES)


class TestNotText:
    @pytest.mark.parametrize("text", [None, 5, ["x"], {"pl": POLISH}])
    def test_anything_but_a_string(self, text):
        assert validate.check(TEMPLATE, text) == "not_text"

    @pytest.mark.parametrize("text", ["", "   ", "\n"])
    def test_an_empty_string(self, text):
        assert validate.check(TEMPLATE, text) == "not_text"

    @pytest.mark.parametrize("char", ["\x07", "\x1b", "\r", "\u0085", " ", " "])
    def test_a_control_character(self, char):
        assert validate.check(TEMPLATE, _with("czeka.", f"czeka.{char}")) == "not_text"


class TestPlaceholders:
    def test_a_dropped_placeholder(self):
        assert validate.check(TEMPLATE, _with("Szkic {id} ", "Szkic ")) == "placeholders"

    def test_a_placeholder_used_twice_must_appear_twice(self):
        assert validate.placeholders(TEMPLATE.english)["id"] == 2
        assert validate.check(TEMPLATE, _with("send {id}`", "send`")) == "placeholders"
        assert validate.check(TEMPLATE, _with("dla {recipients}", "dla {recipients} {id}")) == "placeholders"

    def test_a_renamed_placeholder(self):
        assert validate.check(TEMPLATE, _with("{link}", "{url}")) == "placeholders"

    def test_an_added_placeholder(self):
        assert validate.check(TEMPLATE, _with("czeka.", "czeka {subject}.")) == "placeholders"

    @pytest.mark.parametrize("brace", ["{", "}", "{{", "{0}", "{id:>3}", "{Link}"])
    def test_a_brace_outside_a_placeholder(self, brace):
        assert validate.check(TEMPLATE, _with("czeka.", f"czeka {brace}.")) == "placeholders"


class TestProtected:
    def test_a_protected_string_translated(self):
        assert validate.check(TEMPLATE, _with("!drafts send", "!drafts wyślij")) == "protected"


class TestCommands:
    def test_an_added_command(self):
        assert validate.check(TEMPLATE, _with("czeka.", "czeka, zobacz !status.")) == "commands"

    def test_a_bang_inside_a_word_is_not_a_command(self):
        assert validate.check(TEMPLATE, _with("czeka.", "czeka!ok.")) is None


class TestAddresses:
    @pytest.mark.parametrize("added", ["https://example.com", "http://example.com",
                                       "www.example.com", "alice@example.com"])
    def test_an_added_link_or_address(self, added):
        assert validate.check(TEMPLATE, _with("czeka.", f"czeka, {added}.")) == "addresses"


class TestMarkup:
    @pytest.mark.parametrize("mark", ["`", "*", "_", "#", "[", "]", "<", ">", "|"])
    def test_a_markup_character_added(self, mark):
        assert validate.check(TEMPLATE, _with("czeka.", f"czeka {mark}.")) == "markup"

    def test_a_markup_character_dropped(self):
        assert validate.check(TEMPLATE, _with("`!drafts send {id}`", "!drafts send {id}")) == "markup"


class TestLines:
    def test_an_added_line(self):
        assert validate.check(TEMPLATE, _with("czeka. ", "czeka.\n")) == "lines"

    def test_a_joined_line(self):
        assert validate.check(TEMPLATE, _with(".\nAlbo", ". Albo")) == "lines"


class TestThePolishFixtures:
    def test_every_row_the_tests_seed_is_one_the_job_could_store(self):
        from istota.i18n import registry
        from tests.support import i18n_polish

        for rows in (i18n_polish.DRAFT, i18n_polish.PAGE, i18n_polish.LINK, i18n_polish.LINK_PAGES):
            for template_id, text in rows.items():
                assert validate.check(registry.get(template_id), text) is None, template_id


class TestLength:
    def test_a_translation_far_longer_than_the_english(self):
        limit = 3 * len(TEMPLATE.english) + 40
        padding = " bardzo" * ((limit - len(POLISH)) // 7 + 1)
        assert validate.check(TEMPLATE, _with("czeka.", f"czeka{padding}.")) == "length"

    def test_a_translation_at_the_limit_passes(self):
        limit = 3 * len(TEMPLATE.english) + 40
        text = _with("czeka.", "czeka" + "a" * (limit - len(POLISH)) + ".")
        assert len(text) == limit
        assert validate.check(TEMPLATE, text) is None
        assert validate.check(TEMPLATE, _with("czeka.", "czekaa" + "a" * (limit - len(POLISH)) + ".")) == "length"
