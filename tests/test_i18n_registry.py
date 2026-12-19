"""The template registry's rules and source hash (i18n-catalog spec, Stage 2).

The refusals are checked by handing synthetic `Template`s to the same
`_check_registry` the import runs; the shipped templates are checked as they stand.
"""

from __future__ import annotations

import pytest

from istota.i18n import registry
from istota.i18n.registry import Template


def _ok(english="Draft {id} was sent.", **kwargs):
    return Template(id=kwargs.pop("id", "draft.ack.sent"), english=english, **kwargs)


class TestTheShippedRegistry:
    def test_every_template_passes_the_check(self):
        assert registry._check_registry(registry._TEMPLATES) == registry.TEMPLATES

    def test_ids_are_unique(self):
        ids = [template.id for template in registry._TEMPLATES]
        assert len(ids) == len(set(ids))

    def test_every_english_template_passes_as_its_own_translation(self):
        # A template the validator would refuse as a translation could never be stored.
        from istota.i18n import validate

        refused = {t.id: validate.check(t, t.english) for t in registry._TEMPLATES}
        assert {tid: code for tid, code in refused.items() if code is not None} == {}

    def test_the_draft_templates_are_registered(self):
        assert {t.id for t in registry._TEMPLATES if t.id.startswith("draft.")} >= {
            "draft.notice.single", "draft.notice.link_only", "draft.notice.multi_header",
            "draft.ack.discarded", "draft.ack.not_waiting", "draft.ack.sent",
            "draft.ack.sent_unrecorded", "draft.ack.send_refused", "draft.ack.send_failed",
        }

    def test_an_unknown_id_is_a_key_error(self):
        with pytest.raises(KeyError):
            registry.get("no.such.template")


class TestTheCheck:
    def test_a_well_formed_template_is_kept_by_id(self):
        template = _ok("Draft {id} to {recipients}.\nOpen {link} to review it.",
                       note="Sent after a draft goes out.", safety=True,
                       protected=("Draft",))
        assert registry._check_registry([template]) == {"draft.ack.sent": template}

    @pytest.mark.parametrize("bad_id", [
        "Draft.ack", "draft", "draft..ack", "draft.ack.", "1draft.ack", "draft.Ack", "draft-ack.x", "",
    ])
    def test_an_id_that_is_not_dotted_lowercase_is_refused(self, bad_id):
        with pytest.raises(ValueError, match="dotted lowercase"):
            registry._check_registry([_ok(id=bad_id)])

    def test_a_duplicate_id_is_refused(self):
        with pytest.raises(ValueError, match="twice"):
            registry._check_registry([_ok(), _ok("Another text.")])

    @pytest.mark.parametrize("english", [
        "Draft {id:>3} was sent.",      # format spec
        "Draft {draft.id} was sent.",   # attribute access
        "Draft {ids[0]} was sent.",     # index
        "Draft {0} was sent.",          # positional
        "Draft {id!r} was sent.",       # conversion
        "Draft {{id}} was sent.",       # an escaped literal brace
        "Draft {Id} was sent.",         # not lowercase
        "Draft {id was sent.",          # unclosed
        "Draft id} was sent.",          # a stray closer
    ])
    def test_anything_but_a_plain_placeholder_is_refused(self, english):
        with pytest.raises(ValueError, match="brace"):
            registry._check_registry([_ok(english)])

    def test_a_protected_string_the_english_lacks_is_refused(self):
        with pytest.raises(ValueError, match="protects"):
            registry._check_registry([_ok(protected=("!drafts send",))])

    def test_protected_strings_must_be_a_tuple(self):
        with pytest.raises(ValueError, match="tuple"):
            registry._check_registry([_ok(protected=["Draft"])])

    @pytest.mark.parametrize("english", ["Draft {id}\x1b[31m was sent.", "Draft {id}\r\nwas sent.",
                                         "Draft {id} was sent."])
    def test_a_control_character_is_refused(self, english):
        with pytest.raises(ValueError, match="control"):
            registry._check_registry([_ok(english)])

    @pytest.mark.parametrize("english", [" Draft {id} was sent.", "Draft {id} was sent.\n"])
    def test_surrounding_whitespace_is_refused(self, english):
        with pytest.raises(ValueError, match="whitespace"):
            registry._check_registry([_ok(english)])

    @pytest.mark.parametrize("english", ["", "   "])
    def test_an_empty_english_is_refused(self, english):
        with pytest.raises(ValueError, match="no English"):
            registry._check_registry([_ok(english)])

    def test_a_note_over_two_lines_is_refused(self):
        with pytest.raises(ValueError, match="note"):
            registry._check_registry([_ok(note="Line one.\nLine two.")])


class TestSourceHash:
    def test_the_same_template_hashes_the_same(self):
        assert registry.source_sha256(_ok()) == registry.source_sha256(_ok())

    @pytest.mark.parametrize("changed", [
        _ok("Draft {id} has been sent."),
        _ok(note="After a send."),
        _ok(safety=True),
        _ok(protected=("Draft",)),
    ])
    def test_the_english_the_note_and_each_flag_change_it(self, changed):
        assert registry.source_sha256(changed) != registry.source_sha256(_ok())

    def test_the_id_does_not_change_it(self):
        assert registry.source_sha256(_ok(id="draft.ack.other")) == registry.source_sha256(_ok())
