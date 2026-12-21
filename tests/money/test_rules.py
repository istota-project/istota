"""Tests for money.core.rules — the pure transaction rule engine.

The module this covers is stdlib-only and has no callers yet (spec Stage 1), so
everything here is a direct call. The last class is the one that matters most:
it asserts that a set of rules emitted the way the migration will emit them
resolves every input to the same account `map_monarch_category_with_config`
resolves it to today.
"""

from __future__ import annotations

import dataclasses
import logging
import random
import unicodedata
from datetime import date
from decimal import Decimal

import pytest

from istota.money.config_store import InvalidAccountError
from istota.money.core.categories import Category, derive_from_account
from istota.money.core.importers.base import NormalizedTransaction
from istota.money.core.models import (
    MonarchConfig,
    MonarchCredentials,
    MonarchSyncSettings,
    MonarchTagFilters,
)
from istota.money.core.rules import (
    ACTION_TYPES,
    ACTIONS,
    AMOUNT_OPS,
    BOOK_SLOTS,
    DIRECTIONS,
    FIELDS_V2,
    ORIGINS,
    FIELDS,
    MATCH_KINDS,
    MAX_MATCH_VALUE_CHARS,
    MAX_SUBJECT_CHARS,
    STRING_OPS,
    Classification,
    CompiledRule,
    CompiledRuleV2,
    Condition,
    Resolution,
    Rule,
    RuleHit,
    RuleV2,
    SlotHit,
    book_accounts,
    classify,
    compile_rule,
    compile_rule_v2,
    compile_rules,
    compile_rules_v2_reporting,
    conditions_key,
    matches,
    matches_v2,
    resolve,
    rules_in_scope,
    rules_v2_in_scope,
    rule_v2_as_v1_dict,
    skipped_in,
    sort_key,
    to_rule_v2,
    v1_to_v2,
    validate_rule_fields,
    validate_rule_v2,
)
from istota.money.core.transactions import (
    MONARCH_CATEGORY_MAP,
    account_component,
    map_monarch_category_with_config,
    uncategorized_account,
)


_RULE_DEFAULTS = {
    "id": 1,
    "ledger": "",
    "source": "",
    "field": "category",
    "match_kind": "iexact",
    "match_value": "Groceries",
    "action": "posting_account",
    "target": "Expenses:Food:Groceries",
    "priority": 100,
    "enabled": True,
    "origin": "user",
    "note": "",
}

# The NormalizedTransaction attribute each scalar `field` reads.
SUBJECT_ATTR = {
    "category": "category",
    "account": "account_name",
    "payee": "payee",
    "notes": "notes",
}


def mkrule(**kw) -> Rule:
    return Rule(**{**_RULE_DEFAULTS, **kw})


def mkcompiled(**kw):
    return compile_rule(mkrule(**kw))


def mktxn(**kw) -> NormalizedTransaction:
    base = {"date": date(2026, 1, 15), "amount": -12.50, "payee": "Acme Grocery"}
    return NormalizedTransaction(**{**base, **kw})


class TestVocabulary:
    def test_the_three_enums_are_what_the_spec_names(self):
        assert FIELDS == ("category", "account", "payee", "notes", "tag")
        assert MATCH_KINDS == ("exact", "iexact", "contains")
        assert ACTIONS == ("posting_account", "contra_account", "skip")

    def test_the_two_bounds(self):
        assert MAX_MATCH_VALUE_CHARS == 200
        assert MAX_SUBJECT_CHARS == 512

    def test_every_scalar_field_has_a_subject(self):
        assert set(SUBJECT_ATTR) | {"tag"} == set(FIELDS)


@pytest.mark.parametrize("field_name,attr", sorted(SUBJECT_ATTR.items()))
class TestScalarFieldsAgainstEveryMatchKind:
    def test_exact(self, field_name, attr):
        rule = mkcompiled(field=field_name, match_kind="exact", match_value="Software")
        assert matches(rule, mktxn(**{attr: "Software"}))
        assert not matches(rule, mktxn(**{attr: "software"}))
        assert not matches(rule, mktxn(**{attr: "Software Inc"}))

    def test_iexact(self, field_name, attr):
        rule = mkcompiled(field=field_name, match_kind="iexact", match_value="Software")
        assert matches(rule, mktxn(**{attr: "Software"}))
        assert matches(rule, mktxn(**{attr: "SOFTWARE"}))
        assert not matches(rule, mktxn(**{attr: "Software Inc"}))

    def test_contains(self, field_name, attr):
        rule = mkcompiled(field=field_name, match_kind="contains", match_value="soft")
        assert matches(rule, mktxn(**{attr: "Software"}))
        assert matches(rule, mktxn(**{attr: "MICROSOFT"}))
        assert not matches(rule, mktxn(**{attr: "Hardware"}))

    @pytest.mark.parametrize(
        "kind,value",
        [
            ("exact", "Software"),
            ("iexact", "Software"),
            ("contains", "soft"),
        ],
    )
    def test_an_empty_subject_matches_nothing(self, field_name, attr, kind, value):
        """Derived from the non-empty `match_value`, not from a guard.

        No mutation of `_subject_matches` can turn this red now that `regex` is
        gone — `^$` was the only kind that could match an empty subject. It
        pins the behaviour the fallback depends on, not a line of code.
        """
        rule = mkcompiled(field=field_name, match_kind=kind, match_value=value)
        assert not matches(rule, mktxn(**{attr: ""}))

    def test_a_rule_on_one_field_ignores_the_others(self, field_name, attr):
        rule = mkcompiled(field=field_name, match_kind="iexact", match_value="Software")
        others = {a: "Software" for a in SUBJECT_ATTR.values() if a != attr}
        assert not matches(rule, mktxn(**others))


class TestTagField:
    def test_any_tag_matches(self):
        rule = mkcompiled(field="tag", match_kind="iexact", match_value="Personal")
        assert matches(rule, mktxn(tags=["Business", "Personal"]))
        assert matches(rule, mktxn(tags=["personal"]))
        assert not matches(rule, mktxn(tags=["Business", "Reimbursed"]))

    def test_an_empty_tag_list_matches_nothing(self):
        for kind, value in (
            ("exact", "Personal"),
            ("iexact", "Personal"),
            ("contains", "pers"),
        ):
            rule = mkcompiled(field="tag", match_kind=kind, match_value=value)
            assert not matches(rule, mktxn(tags=[]))
            assert not matches(rule, mktxn(tags=["", ""]))

    def test_exact_on_a_tag_is_case_sensitive(self):
        rule = mkcompiled(field="tag", match_kind="exact", match_value="Personal")
        assert matches(rule, mktxn(tags=["Business", "Personal"]))
        assert not matches(rule, mktxn(tags=["personal"]))

    def test_contains_applies_per_tag(self):
        contains = mkcompiled(field="tag", match_kind="contains", match_value="imb")
        assert matches(contains, mktxn(tags=["Reimbursed"]))
        assert not matches(contains, mktxn(tags=["Business"]))

    def test_an_empty_tag_string_is_not_a_wildcard(self):
        rule = mkcompiled(field="tag", match_kind="contains", match_value="a")
        assert not matches(rule, mktxn(tags=["", ""]))


class TestMatchesRefusals:
    """A hand-edited row must never match everything. `resolve` never raises."""

    def test_a_disabled_rule_never_matches(self):
        rule = mkcompiled(match_value="Groceries", enabled=False)
        assert not matches(rule, mktxn(category="Groceries"))

    def test_an_empty_match_value_matches_nothing(self):
        for kind in MATCH_KINDS:
            rule = mkcompiled(match_kind=kind, match_value="")
            assert not matches(rule, mktxn(category="Groceries"))
            assert not matches(rule, mktxn(category=""))

    @pytest.mark.parametrize("subject", [None, 5, b"Groceries", ["Groceries"]])
    @pytest.mark.parametrize("kind", MATCH_KINDS)
    def test_a_subject_that_is_not_a_string(self, subject, kind):
        """What a JSON null or a SQLite NULL hands the sync path."""
        for attr in SUBJECT_ATTR.values():
            rule = mkcompiled(field="category", match_kind=kind, match_value="Groceries")
            txn = mktxn()
            setattr(txn, attr, subject)
            assert matches(rule, txn) is False

    @pytest.mark.parametrize("tags", ["Personal", None, 5, {"Personal": 1}])
    def test_tags_that_are_not_a_list(self, tags):
        """A bare string is iterable, and `contains` would match a character."""
        txn = mktxn()
        txn.tags = tags
        assert not matches(mkcompiled(field="tag", match_value="Personal"), txn)
        assert not matches(
            mkcompiled(field="tag", match_kind="contains", match_value="a"), txn
        )

    def test_an_empty_match_value_would_otherwise_capture_every_transaction(self):
        """The consequence, not just the predicate: one row, every posting."""
        rules = rules_in_scope(
            compile_rules(
                [
                    mkrule(
                        id=1,
                        priority=10,
                        match_kind="contains",
                        match_value="",
                        target="Expenses:Everything",
                    ),
                    mkrule(
                        id=2,
                        priority=100,
                        match_value="Groceries",
                        target="Expenses:Food:Groceries",
                    ),
                ]
            ),
            "acme",
            "monarch-api",
        )
        res = resolve(mktxn(category="Groceries"), rules)
        assert res.posting_account == "Expenses:Food:Groceries"
        assert [hit.rule_id for hit in res.hits] == [2]

    def test_an_unknown_field_matches_nothing(self):
        rule = mkcompiled(field="amount", match_kind="contains", match_value="1")
        assert not matches(rule, mktxn(category="Groceries", notes="12.50"))

    def test_an_unknown_match_kind_matches_nothing(self):
        """`compile_rule` refuses the row, so `matches` is the second line."""
        rule = CompiledRule(rule=mkrule(match_kind="glob", match_value="Groc*"))
        assert not matches(rule, mktxn(category="Groceries"))


class TestSubjectTruncation:
    def test_a_subject_is_truncated_before_matching(self):
        long_subject = "a" * MAX_SUBJECT_CHARS + "NEEDLE"
        rule = mkcompiled(match_kind="contains", match_value="NEEDLE")
        assert not matches(rule, mktxn(category=long_subject))

    def test_the_last_character_inside_the_bound_still_matches(self):
        subject = "a" * (MAX_SUBJECT_CHARS - 1) + "N"
        rule = mkcompiled(match_kind="contains", match_value="N")
        assert matches(rule, mktxn(category=subject))

    def test_truncation_applies_per_tag(self):
        rule = mkcompiled(field="tag", match_kind="contains", match_value="NEEDLE")
        assert not matches(rule, mktxn(tags=["a" * MAX_SUBJECT_CHARS + "NEEDLE"]))
        assert matches(rule, mktxn(tags=["a" * (MAX_SUBJECT_CHARS - 6) + "NEEDLE"]))

    @pytest.mark.parametrize("kind", MATCH_KINDS)
    def test_truncation_only_ever_removes_a_match(self, kind):
        """A needle past the cut is lost, and nothing is gained.

        `exact` and `iexact` cannot be reached by the cut at all on a row the
        write boundary admits: a subject past the cap is 512 characters and
        `match_value` stops at 200, so the two are unequal cut or uncut.
        """
        subject = "a" * MAX_SUBJECT_CHARS + "NEEDLE"
        value = "NEEDLE" if kind == "contains" else "a" * MAX_MATCH_VALUE_CHARS
        assert not matches(mkcompiled(match_kind=kind, match_value=value), mktxn(category=subject))

    def test_the_value_cap_is_what_makes_that_true_of_exact(self):
        """The one row where the cut could start a match, and what refuses it.

        Reachable only by hand-editing the table: the truncated subject is
        exactly the stored value, so `exact` matches something the untruncated
        subject is not. `validate_rule_fields` is the guard.
        """
        long_value = "a" * MAX_SUBJECT_CHARS
        rule = CompiledRule(rule=mkrule(match_kind="exact", match_value=long_value))
        assert matches(rule, mktxn(category=long_value + "b"))
        with pytest.raises(ValueError):
            validate_rule_fields(
                {
                    "field": "category",
                    "match_kind": "exact",
                    "match_value": long_value,
                    "action": "posting_account",
                    "target": "Expenses:Long",
                }
            )


class TestCompilation:
    @pytest.mark.parametrize("kind", MATCH_KINDS)
    def test_every_kind_in_the_enum_compiles(self, kind):
        assert compile_rule(mkrule(match_kind=kind)).rule.match_kind == kind

    @pytest.mark.parametrize("kind", ["regex", "glob", ""])
    def test_a_kind_this_release_does_not_know_is_refused(self, kind):
        """`regex` is the live case: a hand edit, or a rollback (ISSUE-429)."""
        with pytest.raises(ValueError) as exc:
            compile_rule(mkrule(match_kind=kind))
        assert "match_kind" in str(exc.value)

    def test_the_compiled_rule_exposes_the_ordering_fields(self):
        compiled = mkcompiled(id=7, priority=42)
        assert compiled.id == 7
        assert compiled.priority == 42
        assert compiled.rule.id == 7

    def test_compile_rules_skips_an_unusable_row_and_keeps_the_rest(self, caplog):
        rules = [
            mkrule(id=1, match_value="Groceries"),
            mkrule(id=2, match_kind="regex", match_value="^groc"),
            mkrule(id=3, match_value="Software", target="Expenses:Software"),
        ]
        with caplog.at_level(logging.WARNING, logger="istota.money.core.rules"):
            compiled = compile_rules(rules)
        assert [c.id for c in compiled] == [1, 3]
        assert any("2" in record.getMessage() for record in caplog.records)

    def test_the_warning_names_the_id_and_not_the_match_value(self, caplog):
        """A warning reaches the operator's log channel; the value is user data.

        Both halves are needed: the refusal alone passes if the module stops
        reporting the reason anywhere at all.
        """
        rules = [mkrule(id=2, match_kind="regex", match_value="Rent-Arrears")]
        with caplog.at_level(logging.WARNING, logger="istota.money.core.rules"):
            compile_rules(rules)
        assert caplog.records
        assert not any("Rent-Arrears" in r.getMessage() for r in caplog.records)

        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="istota.money.core.rules"):
            compile_rules(rules)
        assert any("match_kind" in r.getMessage() for r in caplog.records)

    def test_a_dropped_skip_rule_lets_the_transaction_through(self, caplog):
        """Not the safe direction, and the reason the drop is logged."""
        rules = [
            mkrule(id=1, field="tag", match_kind="regex", match_value="Personal",
                   action="skip", target=""),
            mkrule(id=2, match_value="Software", target="Expenses:Software"),
        ]
        with caplog.at_level(logging.WARNING, logger="istota.money.core.rules"):
            compiled = compile_rules(rules)
        res = resolve(mktxn(category="Software", tags=["Personal"]), compiled)
        assert res.skip is False
        assert res.posting_account == "Expenses:Software"
        assert any("1" in r.getMessage() for r in caplog.records)

    def test_compile_rules_preserves_the_order_it_was_given(self):
        rules = [mkrule(id=9), mkrule(id=4), mkrule(id=6)]
        assert [c.id for c in compile_rules(rules)] == [9, 4, 6]


class TestScopeAndOrdering:
    def test_sort_key_is_priority_then_id(self):
        assert sort_key(mkrule(id=3, priority=50)) == (50, 3)
        assert sort_key(mkcompiled(id=3, priority=50)) == (50, 3)

    def test_rules_in_scope_sorts_by_priority_then_id(self):
        rules = compile_rules(
            [
                mkrule(id=5, priority=100),
                mkrule(id=2, priority=50),
                mkrule(id=1, priority=100),
                mkrule(id=9, priority=10),
            ]
        )
        assert [c.id for c in rules_in_scope(rules, "acme", "monarch-api")] == [9, 2, 1, 5]

    def test_a_wildcard_scope_is_in_every_scope(self):
        rules = compile_rules([mkrule(id=1, ledger="", source="")])
        assert len(rules_in_scope(rules, "acme", "monarch-api")) == 1
        assert len(rules_in_scope(rules, "personal", "monarch-csv")) == 1

    def test_both_columns_narrow(self):
        rules = compile_rules(
            [
                mkrule(id=1, ledger="acme", source=""),
                mkrule(id=2, ledger="", source="monarch-csv"),
                mkrule(id=3, ledger="acme", source="monarch-csv"),
                mkrule(id=4, ledger="personal", source="monarch-csv"),
                mkrule(id=5, ledger="acme", source="monarch-api"),
            ]
        )
        assert [c.id for c in rules_in_scope(rules, "acme", "monarch-csv")] == [1, 2, 3]
        assert [c.id for c in rules_in_scope(rules, "personal", "monarch-csv")] == [2, 4]
        assert [c.id for c in rules_in_scope(rules, "other", "other")] == []

    def test_scope_comparison_is_exact(self):
        rules = compile_rules([mkrule(id=1, ledger="Acme")])
        assert rules_in_scope(rules, "acme", "monarch-api") == []

    def test_a_disabled_rule_is_out_of_scope(self):
        rules = compile_rules([mkrule(id=1, enabled=False), mkrule(id=2)])
        assert [c.id for c in rules_in_scope(rules, "acme", "monarch-api")] == [2]


class TestResolve:
    def test_an_empty_rule_list(self):
        res = resolve(mktxn(category="Groceries"), [])
        assert res == Resolution(
            skip=False,
            posting_account=None,
            contra_account=None,
            hits=[],
            considered=0,
        )

    def test_no_rule_matches(self):
        rules = compile_rules([mkrule(id=1, match_value="Software")])
        res = resolve(mktxn(category="Groceries"), rules)
        assert res.posting_account is None
        assert res.contra_account is None
        assert res.hits == []
        assert res.considered == 1

    def test_the_two_slots_fill_from_different_rules(self):
        rules = compile_rules(
            [
                mkrule(
                    id=1,
                    field="category",
                    match_value="Software",
                    action="posting_account",
                    target="Expenses:Business:Software",
                ),
                mkrule(
                    id=2,
                    field="account",
                    match_value="Acme Business",
                    action="contra_account",
                    target="Assets:Bank:Acme-Business",
                ),
            ]
        )
        res = resolve(mktxn(category="Software", account_name="Acme Business"), rules)
        assert res.skip is False
        assert res.posting_account == "Expenses:Business:Software"
        assert res.contra_account == "Assets:Bank:Acme-Business"
        assert res.hits == [
            RuleHit(rule_id=1, action="posting_account", target="Expenses:Business:Software"),
            RuleHit(rule_id=2, action="contra_account", target="Assets:Bank:Acme-Business"),
        ]

    def test_first_match_wins_per_slot(self):
        rules = rules_in_scope(
            compile_rules(
                [
                    mkrule(id=3, priority=30, match_value="Software", target="Expenses:Second"),
                    mkrule(id=1, priority=10, match_value="Software", target="Expenses:First"),
                    mkrule(
                        id=2,
                        priority=20,
                        field="account",
                        match_value="Acme",
                        action="contra_account",
                        target="Assets:Acme",
                    ),
                ]
            ),
            "acme",
            "monarch-api",
        )
        res = resolve(mktxn(category="Software", account_name="Acme"), rules)
        assert res.posting_account == "Expenses:First"
        assert [hit.rule_id for hit in res.hits] == [1, 2]

    def test_first_match_wins_per_slot_in_the_order_given(self):
        """`resolve` does not sort; `rules_in_scope` is what establishes order."""
        rules = compile_rules(
            [
                mkrule(id=1, priority=10, match_value="Software", target="Expenses:First"),
                mkrule(
                    id=2,
                    priority=20,
                    field="account",
                    match_value="Acme",
                    action="contra_account",
                    target="Assets:Acme",
                ),
                mkrule(id=3, priority=30, match_value="Software", target="Expenses:Second"),
            ]
        )
        res = resolve(mktxn(category="Software", account_name="Acme"), rules)
        assert res.posting_account == "Expenses:First"
        assert [hit.rule_id for hit in res.hits] == [1, 2]

    def test_a_shadowed_rule_is_not_a_hit(self):
        rules = rules_in_scope(
            compile_rules(
                [
                    mkrule(
                        id=2, priority=200, match_value="software", target="Expenses:Second"
                    ),
                    mkrule(
                        id=1, priority=100, match_value="Software", target="Expenses:First"
                    ),
                ]
            ),
            "acme",
            "monarch-api",
        )
        res = resolve(mktxn(category="Software"), rules)
        assert [hit.rule_id for hit in res.hits] == [1]
        assert res.considered == 2

    def test_priority_decides_and_id_breaks_the_tie(self):
        rules = rules_in_scope(
            compile_rules(
                [
                    mkrule(id=8, priority=100, match_value="Software", target="Expenses:Eight"),
                    mkrule(id=3, priority=100, match_value="software", target="Expenses:Three"),
                    mkrule(id=9, priority=200, match_value="SOFTWARE", target="Expenses:Nine"),
                ]
            ),
            "acme",
            "monarch-api",
        )
        res = resolve(mktxn(category="Software"), rules)
        assert res.posting_account == "Expenses:Three"

    def test_skip_short_circuits_the_pass(self):
        rules = rules_in_scope(
            compile_rules(
                [
                    mkrule(
                        id=1,
                        priority=50,
                        field="tag",
                        match_value="Personal",
                        action="skip",
                        target="",
                    ),
                    mkrule(id=2, priority=100, match_value="Software", target="Expenses:Software"),
                ]
            ),
            "acme",
            "monarch-api",
        )
        res = resolve(mktxn(category="Software", tags=["Personal"]), rules)
        assert res.skip is True
        assert res.posting_account is None
        assert res.contra_account is None
        assert res.hits == [RuleHit(rule_id=1, action="skip", target="")]
        assert res.considered == 1

    def test_a_skip_that_does_not_match_leaves_the_pass_alone(self):
        rules = rules_in_scope(
            compile_rules(
                [
                    mkrule(
                        id=1,
                        priority=50,
                        field="tag",
                        match_value="Personal",
                        action="skip",
                        target="",
                    ),
                    mkrule(id=2, priority=100, match_value="Software", target="Expenses:Software"),
                ]
            ),
            "acme",
            "monarch-api",
        )
        res = resolve(mktxn(category="Software", tags=["Business"]), rules)
        assert res.skip is False
        assert res.posting_account == "Expenses:Software"
        assert res.considered == 2

    def test_a_skip_after_a_filled_slot_clears_the_slot_and_its_hit(self):
        """The slots and the hits go together, so a trace cannot claim a post."""
        rules = compile_rules(
            [
                mkrule(id=1, match_value="Software", target="Expenses:Software"),
                mkrule(id=2, field="tag", match_value="Personal", action="skip", target=""),
            ]
        )
        res = resolve(mktxn(category="Software", tags=["Personal"]), rules)
        assert res.skip is True
        assert res.posting_account is None
        assert res.contra_account is None
        assert res.hits == [RuleHit(rule_id=2, action="skip", target="")]

    def test_an_unknown_action_is_ignored(self):
        rules = compile_rules(
            [
                mkrule(id=1, match_value="Software", action="rewrite_payee", target="X"),
                mkrule(id=2, match_value="Software", target="Expenses:Software"),
            ]
        )
        res = resolve(mktxn(category="Software"), rules)
        assert res.posting_account == "Expenses:Software"
        assert [hit.rule_id for hit in res.hits] == [2]

    def test_resolve_does_not_raise_on_a_pathological_rule_set(self):
        # Built directly rather than through `compile_rule`, which refuses the
        # unknown kind — this is what reaches `resolve` if a caller skips it.
        rules = [
            CompiledRule(rule=mkrule(id=1, field="nope", match_kind="glob", match_value="")),
            CompiledRule(rule=mkrule(id=2, action="nope", target="")),
        ]
        assert resolve(mktxn(), rules).hits == []


class TestValidateRuleFields:
    def _fields(self, **kw):
        base = {
            "field": "category",
            "match_kind": "iexact",
            "match_value": "Software",
            "action": "posting_account",
            "target": "Expenses:Business:Software",
        }
        base.update(kw)
        return base

    def test_it_returns_a_complete_normalized_row(self):
        out = validate_rule_fields(
            {
                "field": "category",
                "match_value": "Software",
                "action": "posting_account",
                "target": "Expenses:Business:Software",
            }
        )
        assert out == {
            "ledger": "",
            "source": "",
            "field": "category",
            "match_kind": "iexact",
            "match_value": "Software",
            "action": "posting_account",
            "target": "Expenses:Business:Software",
            "priority": 100,
            "enabled": True,
            "origin": "",
            "note": "",
        }

    def test_it_does_not_mutate_its_argument(self):
        given = self._fields()
        validate_rule_fields(given)
        assert given == self._fields()

    @pytest.mark.parametrize("key", ["field", "match_value", "action"])
    def test_a_missing_required_key(self, key):
        fields = self._fields()
        del fields[key]
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(fields)
        assert key in str(exc.value)

    def test_an_unknown_key_is_refused(self):
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(self._fields(amount_over=500))
        assert "amount_over" in str(exc.value)

    def test_the_id_and_the_timestamps_are_not_rule_fields(self):
        for key in ("id", "created_at", "updated_at"):
            with pytest.raises(ValueError):
                validate_rule_fields(self._fields(**{key: "x"}))

    @pytest.mark.parametrize("value", FIELDS)
    def test_every_field_in_the_enum_is_accepted(self, value):
        out = validate_rule_fields(self._fields(field=value))
        assert out["field"] == value

    @pytest.mark.parametrize("value", MATCH_KINDS)
    def test_every_match_kind_in_the_enum_is_accepted(self, value):
        out = validate_rule_fields(self._fields(match_kind=value, match_value="soft"))
        assert out["match_kind"] == value

    @pytest.mark.parametrize("value", ACTIONS)
    def test_every_action_in_the_enum_is_accepted(self, value):
        target = "" if value == "skip" else "Expenses:Business:Software"
        out = validate_rule_fields(self._fields(action=value, target=target))
        assert out["action"] == value

    @pytest.mark.parametrize(
        "key,value",
        [
            ("field", "amount"),
            ("match_kind", "glob"),
            ("action", "rewrite_payee"),
        ],
    )
    def test_a_value_outside_its_enum(self, key, value):
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(self._fields(**{key: value}))
        assert value in str(exc.value)

    @pytest.mark.parametrize("value", ["", "   ", None, 5])
    def test_an_empty_or_non_string_match_value(self, value):
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(self._fields(match_value=value))
        assert "match_value" in str(exc.value)

    def test_an_over_long_match_value(self):
        ok = validate_rule_fields(self._fields(match_value="x" * MAX_MATCH_VALUE_CHARS))
        assert len(ok["match_value"]) == MAX_MATCH_VALUE_CHARS
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(self._fields(match_value="x" * (MAX_MATCH_VALUE_CHARS + 1)))
        assert str(MAX_MATCH_VALUE_CHARS) in str(exc.value)

    def test_a_padded_match_value_is_stored_verbatim(self):
        """Refused only when it is *all* whitespace; otherwise the spaces stay."""
        out = validate_rule_fields(self._fields(match_kind="exact", match_value="  Software  "))
        assert out["match_value"] == "  Software  "
        rule = compile_rule(Rule(id=1, **out))
        assert matches(rule, mktxn(category="  Software  "))
        assert not matches(rule, mktxn(category="Software"))

    def test_a_target_that_is_not_a_beancount_account(self):
        """Named by field and constraint, and never by value.

        This assertion used to require the opposite — that the message quote
        the target back — which is what let `_check_map_account`'s
        `{value!r}` reach an HTTP response body through the create and update
        routes. The spec's error-handling section is explicit: "A validation
        message never echoes the user's `match_value` or `target`", because
        both reach an HTTP response and a Talk-delivered error.
        """
        with pytest.raises(InvalidAccountError) as exc:
            validate_rule_fields(self._fields(target="not an account"))
        message = str(exc.value)
        assert "not an account" not in message
        assert "target" in message

    def test_the_account_check_covers_the_contra_slot_too(self):
        with pytest.raises(InvalidAccountError):
            validate_rule_fields(self._fields(action="contra_account", target="nope"))

    def test_an_invalid_account_is_also_a_value_error(self):
        with pytest.raises(ValueError):
            validate_rule_fields(self._fields(target="nope"))

    def test_a_skip_with_a_target(self):
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(self._fields(action="skip", target="Expenses:Whatever"))
        assert "skip" in str(exc.value)

    def test_a_skip_with_no_target_is_fine(self):
        out = validate_rule_fields(self._fields(action="skip", target=""))
        assert out["target"] == ""

    @pytest.mark.parametrize("value", [0, 9999, 50])
    def test_a_priority_inside_the_bound(self, value):
        assert validate_rule_fields(self._fields(priority=value))["priority"] == value

    @pytest.mark.parametrize("value", [-1, 10000, "100", 1.5, None])
    def test_a_priority_outside_the_bound_or_not_an_int(self, value):
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(self._fields(priority=value))
        assert "priority" in str(exc.value)

    def test_a_bool_is_not_a_priority(self):
        with pytest.raises(ValueError):
            validate_rule_fields(self._fields(priority=True))

    def test_regex_is_refused_at_the_write_boundary(self):
        """ISSUE-429: the kind is out of the vocabulary, not merely unused."""
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(self._fields(match_kind="regex", match_value="^soft"))
        assert "regex" in str(exc.value)

    @pytest.mark.parametrize(
        "given,expected",
        [(True, True), (False, False), (1, True), (0, False)],
    )
    def test_enabled_takes_a_bool_or_the_two_ints_the_column_holds(self, given, expected):
        assert validate_rule_fields(self._fields(enabled=given))["enabled"] is expected

    @pytest.mark.parametrize("value", ["false", "true", "0", "", None, 2, -1])
    def test_enabled_is_never_coerced_from_a_string(self, value):
        """`bool("false")` is True, and the CLI hands through argparse strings."""
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(self._fields(enabled=value))
        assert "enabled" in str(exc.value)

    @pytest.mark.parametrize("value", ORIGINS)
    def test_every_origin_in_the_enum_is_accepted(self, value):
        assert validate_rule_fields(self._fields(origin=value))["origin"] == value

    def test_an_origin_outside_the_enum(self):
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(self._fields(origin="imported"))
        assert "imported" in str(exc.value)

    @pytest.mark.parametrize("key", ["ledger", "source", "note"])
    def test_the_free_text_columns_must_be_strings(self, key):
        assert validate_rule_fields(self._fields(**{key: "x"}))[key] == "x"
        with pytest.raises(ValueError) as exc:
            validate_rule_fields(self._fields(**{key: 3}))
        assert key in str(exc.value)

    def test_a_validated_row_builds_a_rule_that_compiles(self):
        out = validate_rule_fields(self._fields(match_kind="contains", match_value="soft"))
        compiled = compile_rule(Rule(id=1, **out))
        assert matches(compiled, mktxn(category="Software"))


# =============================================================================
# Equivalence with the mapping this replaces
# =============================================================================


def legacy_account(category: str, mapping: dict[str, str]) -> str:
    """What `map_monarch_category_with_config` answers today."""
    config = MonarchConfig(
        credentials=MonarchCredentials(),
        sync=MonarchSyncSettings(),
        accounts={},
        categories=dict(mapping),
        tags=MonarchTagFilters(),
    )
    return map_monarch_category_with_config(category, config)


def migrated_rules(mapping: dict[str, str], *, priority: int, start_id: int) -> list[Rule]:
    """Emit one flat category map the way the spec's migration emits it.

    Old semantics are exact-over-the-whole-map, then case-insensitive-over-the-
    whole-map, so an ordered list of `iexact` rules reproduces them unless two
    keys collide case-insensitively. A colliding group emits each member as an
    `exact` rule ten points ahead of the `iexact` tier, plus one `iexact` rule
    for the group's representative.

    The representative is the group's **first key in map order**, which is the
    key the old case-insensitive scan (`for key, value in config.categories`)
    would have returned. The spec's migration section says "first key by sort
    order", which differs whenever a group's map order is not its sort order —
    see the last test in this file.
    """
    groups: dict[str, list[str]] = {}
    for key in mapping:
        groups.setdefault(key.lower(), []).append(key)

    def rule(rule_id: int, key: str, kind: str, prio: int) -> Rule:
        return Rule(
            id=rule_id,
            ledger="",
            source="",
            field="category",
            match_kind=kind,
            match_value=key,
            action="posting_account",
            target=mapping[key],
            priority=prio,
            enabled=True,
            origin="migrated",
            note="",
        )

    rules: list[Rule] = []
    next_id = start_id
    for keys in groups.values():
        if len(keys) > 1:
            for key in keys:
                rules.append(rule(next_id, key, "exact", priority - 10))
                next_id += 1
    for keys in groups.values():
        rules.append(rule(next_id, keys[0], "iexact", priority))
        next_id += 1
    return rules


def resolved_account(category: str, mapping: dict[str, str]) -> str:
    """What the engine answers over migrated user rules plus the seeded map."""
    rules = migrated_rules(mapping, priority=100, start_id=1)
    rules += migrated_rules(MONARCH_CATEGORY_MAP, priority=900, start_id=100_000)
    scoped = rules_in_scope(compile_rules(rules), "acme", "monarch-api")
    res = resolve(mktxn(category=category), scoped)
    if res.posting_account is not None:
        return res.posting_account
    return f"Expenses:Uncategorized:{account_component(category)}"


CATEGORY_MAPS = {
    "empty": {},
    "no collisions": {
        "Software": "Expenses:Business:Software",
        "Consulting": "Income:Consulting",
    },
    "shadowing the shipped map": {
        "groceries": "Expenses:Groceries-Override",
        "Rent": "Expenses:Housing:Office-Rent",
    },
    "a case collision": {
        "Software": "Expenses:Business:Software",
        "software": "Expenses:Personal:Software",
        "SOFTWARE": "Expenses:Other:Software",
    },
    "lower and casefold disagree": {
        # 'STRASSE'.casefold() == 'Straße'.casefold(), and their .lower()s
        # differ. Swapping the engine to casefold turns this map's cases red,
        # which is the point: the lookup this replaces uses .lower().
        "Straße": "Expenses:Strasse-Eszett",
        "STRASSE": "Expenses:Strasse-Caps",
    },
    "a collision plus a plain key": {
        "Rent": "Expenses:Housing:Office-Rent",
        "rent": "Expenses:Housing:Home-Rent",
        "Software": "Expenses:Business:Software",
    },
}

CATEGORIES = [
    "Software",
    "software",
    "SOFTWARE",
    "SoFtWaRe",
    "Groceries",
    "groceries",
    "Rent",
    "RENT",
    "rent",
    "Consulting",
    "Food & Drink",
    "food & drink",
    "Internet Services (Reimbursed)",
    "Not In Any Map",
    "",
    "  ",
    "Ünïcode",
    "Straße",
    "STRASSE",
    "strasse",
    "straße",
]


class TestEquivalenceWithTheMappingThisReplaces:
    """The migration is behaviour-preserving. This is the test that says so."""

    @pytest.mark.parametrize("map_name", sorted(CATEGORY_MAPS))
    @pytest.mark.parametrize("category", CATEGORIES)
    def test_same_account_as_the_legacy_lookup(self, map_name, category):
        mapping = CATEGORY_MAPS[map_name]
        assert resolved_account(category, mapping) == legacy_account(category, mapping)

    def test_the_shipped_map_alone_still_answers(self):
        for category in CATEGORIES:
            assert resolved_account(category, {}) == legacy_account(category, {})

    def test_a_generated_sweep(self):
        rng = random.Random(20260905)
        names = ["Software", "Rent", "Groceries", "Travel", "Fees"]
        cases = names + [n.lower() for n in names] + [n.upper() for n in names] + ["Nope", ""]
        for _ in range(200):
            mapping: dict[str, str] = {}
            for name in rng.sample(names, rng.randint(0, len(names))):
                for variant in rng.sample([name, name.lower(), name.upper()], rng.randint(1, 3)):
                    suffix = rng.randint(1, 3)
                    mapping[variant] = f"Expenses:Gen:{account_component(variant)}-{suffix}"
            for category in cases:
                assert resolved_account(category, mapping) == legacy_account(category, mapping), (
                    f"category={category!r} mapping={mapping!r}"
                )

    def test_the_uncategorized_fallback_is_reached_through_no_rule(self):
        rules = rules_in_scope(
            compile_rules(migrated_rules(MONARCH_CATEGORY_MAP, priority=900, start_id=1)),
            "acme",
            "monarch-api",
        )
        assert resolve(mktxn(category="Not In Any Map"), rules).posting_account is None
        assert legacy_account("Not In Any Map", {}) == "Expenses:Uncategorized:NotInAnyMap"

    def test_neither_engine_normalizes_unicode(self):
        """NFC and NFD are different subjects here, exactly as they are today."""
        nfc = unicodedata.normalize("NFC", "Café")
        nfd = unicodedata.normalize("NFD", "Café")
        assert nfc != nfd
        mapping = {nfc: "Expenses:Cafe"}
        assert legacy_account(nfd, mapping).startswith("Expenses:Uncategorized")
        assert resolved_account(nfd, mapping) == legacy_account(nfd, mapping)
        assert resolved_account(nfc, mapping) == "Expenses:Cafe"

    def test_the_collision_representative_follows_map_order_not_sort_order(self):
        """Why `migrated_rules` picks the first key in map order.

        The old scan returns the first case-insensitive match in map order, so a
        group written lowercase-first resolves an unseen casing to the lowercase
        key's account. Emitting the sort-order-first key instead would answer
        with the other account, which is the one shape where the spec's
        migration wording is not behaviour-preserving.
        """
        mapping = {"software": "Expenses:Lowercase", "Software": "Expenses:Uppercase"}
        assert legacy_account("SOFTWARE", mapping) == "Expenses:Lowercase"
        assert resolved_account("SOFTWARE", mapping) == "Expenses:Lowercase"
        assert sorted(mapping)[0] == "Software"


# =============================================================================
# Rules v2: conditions, actions, classification and booking
# =============================================================================


def mkv2(
    *,
    conditions,
    actions,
    id=1,
    priority=100,
    source="",
    enabled=True,
    name="",
    origin="user",
    note="",
    hint=False,
) -> RuleV2:
    return RuleV2(
        id=id,
        name=name,
        source=source,
        priority=priority,
        enabled=enabled,
        origin=origin,
        note=note,
        conditions=tuple(
            c if isinstance(c, Condition) else Condition(*c) for c in conditions
        ),
        actions=tuple(actions),
        hint=hint,
    )


def c2(**kw) -> CompiledRuleV2:
    return compile_rule_v2(mkv2(**kw))


def one(field_name, op, value, **kw) -> CompiledRuleV2:
    """A rule with one condition and a harmless action, for matching tests."""
    return c2(
        conditions=[(field_name, op, value)],
        actions=[{"type": "notes", "notes": "matched"}],
        **kw,
    )


def mkcategory(id=1, *, account="Expenses:Business:Software", ledger_accounts=None, **kw):
    base = {
        "name": "Software",
        "group_name": "Business",
        "kind": "expense",
        "archived": False,
        "origin": "user",
    }
    base.update(kw)
    return Category(id=id, account=account, ledger_accounts=dict(ledger_accounts or {}), **base)


V2_STRING_SUBJECTS = {
    "description": "description",
    "payee": "payee",
    "category": "category",
    "subcategory": "subcategory",
    "account": "account_name",
    "notes": "notes",
    "ledger_account": "ledger_account",
}


class TestV2Vocabulary:
    def test_the_vocabularies_are_what_the_spec_names(self):
        assert FIELDS_V2 == (
            "description", "payee", "category", "subcategory", "type",
            "account", "notes", "tag", "amount", "direction", "ledger_account",
        )
        assert STRING_OPS == ("exact", "iexact", "contains", "starts_with")
        assert AMOUNT_OPS == ("eq", "gt", "gte", "lt", "lte", "between")
        assert ACTION_TYPES == ("skip", "rename", "category", "notes", "tags", "book", "split")
        assert BOOK_SLOTS == ("posting", "contra")
        assert DIRECTIONS == ("debit", "credit")

    def test_every_field_has_a_subject_or_a_special_case(self):
        assert set(V2_STRING_SUBJECTS) | {"type", "tag", "amount", "direction"} == set(
            FIELDS_V2
        )


class TestNormalizedTransactionAttributes:
    def test_the_new_attributes_default_to_empty(self):
        txn = NormalizedTransaction(date(2026, 1, 1), -5.0, "Acme")
        assert txn.description == ""
        assert txn.subcategory == ""
        assert txn.txn_type == ""

    def test_the_existing_positional_order_is_unchanged(self):
        txn = NormalizedTransaction(
            date(2026, 1, 1), -5.0, "Acme", "Software", "Checking", "a note",
            ["t"], "src-1", {"k": 1},
        )
        assert (txn.category, txn.account_name, txn.notes) == ("Software", "Checking", "a note")
        assert (txn.tags, txn.source_id, txn.raw) == (["t"], "src-1", {"k": 1})


@pytest.mark.parametrize("field_name,attr", sorted(V2_STRING_SUBJECTS.items()))
class TestV2StringConditions:
    def test_exact_is_case_sensitive(self, field_name, attr):
        rule = one(field_name, "exact", "Software")
        assert matches_v2(rule, mktxn(**{attr: "Software"}))
        assert not matches_v2(rule, mktxn(**{attr: "software"}))
        assert not matches_v2(rule, mktxn(**{attr: "Software Inc"}))

    def test_iexact(self, field_name, attr):
        rule = one(field_name, "iexact", "Software")
        assert matches_v2(rule, mktxn(**{attr: "SOFTWARE"}))
        assert not matches_v2(rule, mktxn(**{attr: "Software Inc"}))

    def test_contains(self, field_name, attr):
        rule = one(field_name, "contains", "soft")
        assert matches_v2(rule, mktxn(**{attr: "MICROSOFT"}))
        assert not matches_v2(rule, mktxn(**{attr: "Hardware"}))

    def test_starts_with_is_case_insensitive(self, field_name, attr):
        rule = one(field_name, "starts_with", "github")
        assert matches_v2(rule, mktxn(**{attr: "GITHUB *SPONSORS"}))
        assert matches_v2(rule, mktxn(**{attr: "github"}))
        assert not matches_v2(rule, mktxn(**{attr: "PAYPAL *GITHUB"}))

    @pytest.mark.parametrize("op", STRING_OPS)
    def test_an_empty_subject_matches_nothing(self, field_name, attr, op):
        assert not matches_v2(one(field_name, op, "x"), mktxn(**{attr: ""}))

    def test_the_subject_is_truncated(self, field_name, attr):
        rule = one(field_name, "contains", "NEEDLE")
        assert not matches_v2(rule, mktxn(**{attr: "a" * MAX_SUBJECT_CHARS + "NEEDLE"}))
        assert matches_v2(rule, mktxn(**{attr: "a" * (MAX_SUBJECT_CHARS - 6) + "NEEDLE"}))

    def test_a_subject_that_is_not_a_string(self, field_name, attr):
        txn = mktxn()
        setattr(txn, attr, None)
        assert matches_v2(one(field_name, "contains", "a"), txn) is False


class TestV2TypeAndTagConditions:
    def test_type_takes_exact_and_iexact(self):
        assert matches_v2(one("type", "exact", "debit"), mktxn(txn_type="debit"))
        assert not matches_v2(one("type", "exact", "Debit"), mktxn(txn_type="debit"))
        assert matches_v2(one("type", "iexact", "Debit"), mktxn(txn_type="debit"))

    @pytest.mark.parametrize("op", ["contains", "starts_with"])
    def test_type_refuses_the_partial_ops(self, op):
        with pytest.raises(ValueError):
            one("type", op, "deb")

    def test_tag_matches_any_source_tag(self):
        rule = one("tag", "starts_with", "biz")
        assert matches_v2(rule, mktxn(tags=["Personal", "Business"])) is False
        assert matches_v2(rule, mktxn(tags=["Personal", "BIZ-travel"]))
        assert matches_v2(one("tag", "iexact", "personal"), mktxn(tags=["Personal"]))

    def test_tags_that_are_not_a_list_match_nothing(self):
        txn = mktxn()
        txn.tags = "Personal"
        assert not matches_v2(one("tag", "contains", "a"), txn)


class TestAmountConditions:
    def test_amount_compares_as_decimal_not_float(self):
        """`0.1 + 0.2` is 0.30000000000000004 as a float, 0.30 in cents."""
        rule = one("amount", "eq", "0.30")
        assert matches_v2(rule, mktxn(amount=0.1 + 0.2))
        assert matches_v2(rule, mktxn(amount=-(0.1 + 0.2)))
        assert not matches_v2(rule, mktxn(amount=0.31))

    def test_amount_is_the_absolute_value(self):
        rule = one("amount", "gt", "500")
        assert matches_v2(rule, mktxn(amount=-600.0))
        assert matches_v2(rule, mktxn(amount=600.0))
        assert not matches_v2(rule, mktxn(amount=-500.0))

    @pytest.mark.parametrize(
        "op,value,hits,misses",
        [
            ("gt", "20", [20.01], [20.0, 19.99]),
            ("gte", "20", [20.0, 20.01], [19.99]),
            ("lt", "20", [19.99], [20.0, 20.01]),
            ("lte", "20", [20.0, 19.99], [20.01]),
            ("eq", "19.99", [19.99, -19.99], [19.98, 20.0]),
        ],
    )
    def test_each_comparison_at_its_boundary(self, op, value, hits, misses):
        rule = one("amount", op, value)
        for amount in hits:
            assert matches_v2(rule, mktxn(amount=amount)), amount
        for amount in misses:
            assert not matches_v2(rule, mktxn(amount=amount)), amount

    def test_between_is_inclusive_at_both_ends(self):
        rule = one("amount", "between", {"min": "10", "max": "20.50"})
        for amount in (10.0, -10.0, 15.0, 20.5):
            assert matches_v2(rule, mktxn(amount=amount)), amount
        for amount in (9.99, 20.51):
            assert not matches_v2(rule, mktxn(amount=amount)), amount

    @pytest.mark.parametrize("amount", [float("nan"), float("inf"), None, "12.00", True, 1e40])
    def test_an_amount_the_engine_cannot_read_matches_nothing(self, amount):
        txn = mktxn()
        txn.amount = amount
        assert matches_v2(one("amount", "gte", "0"), txn) is False
        assert matches_v2(one("direction", "is", "credit"), txn) is False

    def test_an_integer_or_decimal_amount_is_read(self):
        assert matches_v2(one("amount", "eq", "12"), mktxn(amount=12))
        assert matches_v2(one("amount", "eq", "12.5"), mktxn(amount=Decimal("-12.50")))


class TestDirectionCondition:
    def test_a_negative_amount_is_a_debit(self):
        assert matches_v2(one("direction", "is", "debit"), mktxn(amount=-1.0))
        assert not matches_v2(one("direction", "is", "credit"), mktxn(amount=-1.0))

    def test_a_positive_amount_is_a_credit(self):
        assert matches_v2(one("direction", "is", "credit"), mktxn(amount=1.0))

    def test_zero_is_a_credit(self):
        """An authorization row with amount 0: `amount < 0` is false."""
        assert matches_v2(one("direction", "is", "credit"), mktxn(amount=0.0))
        assert not matches_v2(one("direction", "is", "debit"), mktxn(amount=0.0))

    def test_expenses_over_500_does_not_match_a_refund(self):
        rule = c2(
            conditions=[("direction", "is", "debit"), ("amount", "gt", "500")],
            actions=[{"type": "notes", "notes": "big"}],
        )
        assert matches_v2(rule, mktxn(amount=-600.0))
        assert not matches_v2(rule, mktxn(amount=600.0))


class TestMultiCondition:
    def test_every_condition_must_match(self):
        rule = c2(
            conditions=[("description", "contains", "GITHUB"), ("amount", "gt", "20")],
            actions=[{"type": "notes", "notes": "x"}],
        )
        assert matches_v2(rule, mktxn(description="GITHUB SPONSORS", amount=-25.0))
        assert not matches_v2(rule, mktxn(description="GITHUB SPONSORS", amount=-5.0))
        assert not matches_v2(rule, mktxn(description="GITLAB", amount=-25.0))


class TestMatchesV2Refusals:
    def test_a_disabled_rule_matches_nothing(self):
        rule = one("payee", "iexact", "Acme Grocery", enabled=False)
        assert not matches_v2(rule, mktxn())

    def test_a_rule_with_no_conditions_matches_nothing(self):
        """`all([])` is True; one such row would capture every transaction."""
        rule = CompiledRuleV2(
            rule=mkv2(conditions=[], actions=[{"type": "skip", "ledger": ""}]),
            conditions=(),
        )
        assert not matches_v2(rule, mktxn())

    def test_a_hand_built_rule_with_an_unknown_field_or_an_empty_value(self):
        for raw in (("nope", "exact", "x"), ("payee", "glob", "Acme*"), ("payee", "contains", "")):
            rule = CompiledRuleV2(
                rule=mkv2(conditions=[raw], actions=[{"type": "notes", "notes": "x"}]),
                conditions=(Condition(*raw),),
            )
            assert not matches_v2(rule, mktxn(payee="Acme")), raw


class TestCompileV2:
    @pytest.mark.parametrize(
        "condition",
        [
            ("nope", "exact", "x"),
            ("payee", "regex", "^a"),
            ("payee", "contains", ""),
            ("payee", "contains", "   "),
            ("payee", "contains", 5),
            ("amount", "contains", "5"),
            ("amount", "gt", "abc"),
            ("amount", "gt", "-5"),
            ("amount", "gt", "1.234"),
            ("amount", "between", {"min": "20", "max": "10"}),
            ("amount", "between", "10"),
            ("direction", "is", "sideways"),
        ],
    )
    def test_a_condition_this_release_cannot_use_is_refused(self, condition):
        with pytest.raises(ValueError):
            one(*condition)

    def test_a_rule_with_no_conditions_or_no_actions_is_refused(self):
        with pytest.raises(ValueError):
            c2(conditions=[], actions=[{"type": "skip", "ledger": ""}])
        with pytest.raises(ValueError):
            c2(conditions=[("payee", "exact", "x")], actions=[])

    @pytest.mark.parametrize(
        "action",
        [
            {"type": "split"},
            {"type": "book", "ledger": "", "slot": "posting", "account": "nope"},
            {"type": "category", "category_id": "7"},
            {"type": "tags", "add": "business"},
            "skip",
        ],
    )
    def test_an_action_this_release_cannot_use_is_refused(self, action):
        with pytest.raises(ValueError):
            c2(conditions=[("payee", "exact", "x")], actions=[action])

    def test_reporting_drops_by_id_and_logs_no_value(self, caplog):
        rules = [
            mkv2(id=1, conditions=[("payee", "exact", "A")], actions=[{"type": "notes", "notes": "x"}]),
            mkv2(id=2, conditions=[("payee", "regex", "Rent-Arrears")], actions=[{"type": "skip", "ledger": ""}]),
            mkv2(id=3, conditions=[("payee", "exact", "B")], actions=[{"type": "notes", "notes": "y"}]),
        ]
        with caplog.at_level(logging.WARNING, logger="istota.money.core.rules"):
            compiled, dropped = compile_rules_v2_reporting(rules)
        assert [c.id for c in compiled] == [1, 3]
        assert dropped == [2]
        assert any("2" in r.getMessage() for r in caplog.records)
        assert not any("Rent-Arrears" in r.getMessage() for r in caplog.records)


class TestScopeV2:
    def test_in_scope_filters_source_and_enabled_and_sorts(self):
        act = [{"type": "notes", "notes": "x"}]
        rules = [
            c2(id=5, priority=100, conditions=[("payee", "exact", "a")], actions=act),
            c2(id=2, priority=50, source="monarch-csv", conditions=[("payee", "exact", "b")], actions=act),
            c2(id=1, priority=100, source="monarch-api", conditions=[("payee", "exact", "c")], actions=act),
            c2(id=9, priority=10, enabled=False, conditions=[("payee", "exact", "d")], actions=act),
        ]
        assert [c.id for c in rules_v2_in_scope(rules, "monarch-api")] == [1, 5]
        assert [c.id for c in rules_v2_in_scope(rules, "monarch-csv")] == [2, 5]
        assert sort_key(rules[0]) == (100, 5)


class TestClassify:
    def test_no_rules(self):
        cls = classify(mktxn(), [])
        assert cls == Classification()
        assert cls.skip is False and cls.skip_ledgers == frozenset()
        assert cls.payee is None and cls.category_id is None and cls.notes is None
        assert cls.tags == () and cls.book == {} and cls.hits == [] and cls.considered == 0

    def test_rename_category_and_notes_fill_first_wins(self):
        rules = [
            c2(id=1, priority=10, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "rename", "payee": "Acme"}, {"type": "category", "category_id": 4}]),
            c2(id=2, priority=20, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "rename", "payee": "Other"}, {"type": "notes", "notes": "groceries"},
                        {"type": "category", "category_id": 9}]),
        ]
        cls = classify(mktxn(), rules)
        assert cls.payee == "Acme"
        assert cls.category_id == 4
        assert cls.notes == "groceries"
        assert cls.hits == [
            SlotHit(1, "payee", "Acme"),
            SlotHit(1, "category", 4),
            SlotHit(2, "notes", "groceries"),
        ]
        assert cls.considered == 2

    def test_tags_union_over_every_matching_rule(self):
        rules = [
            c2(id=1, priority=10, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "tags", "add": ["business", "food"]}]),
            c2(id=2, priority=20, conditions=[("payee", "contains", "grocery")],
               actions=[{"type": "tags", "add": ["business", "reimbursable"]}]),
        ]
        cls = classify(mktxn(), rules)
        assert cls.tags == ("business", "food", "reimbursable")
        assert [(h.rule_id, h.slot) for h in cls.hits] == [(1, "tags"), (2, "tags")]

    def test_a_global_skip_ends_the_pass_and_clears_the_slots(self):
        rules = [
            c2(id=1, priority=10, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "rename", "payee": "Acme"}, {"type": "tags", "add": ["x"]}]),
            c2(id=2, priority=20, conditions=[("tag", "iexact", "personal")],
               actions=[{"type": "skip", "ledger": ""}]),
            c2(id=3, priority=30, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "notes", "notes": "never"}]),
        ]
        cls = classify(mktxn(tags=["Personal"]), rules)
        assert cls.skip is True
        assert cls.payee is None and cls.tags == () and cls.notes is None
        assert cls.hits == [SlotHit(2, "skip", "")]
        assert cls.considered == 2

    def test_a_ledger_skip_does_not_end_the_pass(self):
        rules = [
            c2(id=1, priority=10, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "skip", "ledger": "business"}]),
            c2(id=2, priority=20, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "skip", "ledger": "business"}, {"type": "rename", "payee": "Acme"}]),
        ]
        cls = classify(mktxn(), rules)
        assert cls.skip is False
        assert cls.skip_ledgers == frozenset({"business"})
        assert cls.payee == "Acme"
        assert cls.hits == [SlotHit(1, "skip:business", ""), SlotHit(2, "payee", "Acme")]
        assert skipped_in(cls, "Business") is True
        assert skipped_in(cls, "household") is False

    def test_conditions_see_source_values_not_a_rename(self):
        rules = [
            c2(id=1, priority=10, conditions=[("payee", "contains", "github")],
               actions=[{"type": "rename", "payee": "GitHub"}]),
            c2(id=2, priority=20, conditions=[("payee", "exact", "GitHub")],
               actions=[{"type": "notes", "notes": "renamed payee seen"}]),
            c2(id=3, priority=30, conditions=[("payee", "exact", "GITHUB *SPONSORS")],
               actions=[{"type": "tags", "add": ["source-payee-seen"]}]),
        ]
        txn = mktxn(payee="GITHUB *SPONSORS")
        cls = classify(txn, rules)
        assert cls.payee == "GitHub"
        assert cls.notes is None
        assert cls.tags == ("source-payee-seen",)
        assert txn.payee == "GITHUB *SPONSORS"

    def test_book_fills_first_wins_per_ledger_and_slot(self):
        rules = [
            c2(id=1, priority=10, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "book", "ledger": "business", "slot": "posting", "account": "Expenses:First"}]),
            c2(id=2, priority=20, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "book", "ledger": "business", "slot": "posting", "account": "Expenses:Second"},
                        {"type": "book", "ledger": "business", "slot": "contra", "account": "Assets:Card"}]),
        ]
        cls = classify(mktxn(), rules)
        assert cls.book == {
            ("business", "posting"): "Expenses:First",
            ("business", "contra"): "Assets:Card",
        }
        assert [h.slot for h in cls.hits] == ["book:business:posting", "book:business:contra"]

    def test_a_global_book_shadows_a_later_ledger_book_for_the_same_slot(self):
        """`ledger=''` fills that slot in every ledger, so a later row finds it full.

        This is v1's one posting slot per run: a global rule ahead of a
        ledger-scoped one won in that ledger's run, and the migration keeps it.
        """
        rules = [
            c2(id=1, priority=10, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "book", "ledger": "", "slot": "posting", "account": "Expenses:Global"}]),
            c2(id=2, priority=20, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "book", "ledger": "business", "slot": "posting", "account": "Expenses:Ledger"}]),
        ]
        cls = classify(mktxn(), rules)
        assert cls.book == {("", "posting"): "Expenses:Global"}
        assert book_accounts(cls, mktxn(), ledger="business", categories={}, fallback_contra="Assets:X")[0] == (
            "Expenses:Global"
        )

    def test_a_ledger_book_ahead_of_a_global_one_keeps_both(self):
        rules = [
            c2(id=1, priority=10, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "book", "ledger": "business", "slot": "posting", "account": "Expenses:Ledger"}]),
            c2(id=2, priority=20, conditions=[("payee", "contains", "acme")],
               actions=[{"type": "book", "ledger": "", "slot": "posting", "account": "Expenses:Global"}]),
        ]
        cls = classify(mktxn(), rules)
        assert cls.book == {
            ("business", "posting"): "Expenses:Ledger",
            ("", "posting"): "Expenses:Global",
        }

    def test_one_rule_naming_a_ledger_and_every_ledger_keeps_both(self):
        """Within one rule the order of the two actions does not matter."""
        rule = c2(conditions=[("payee", "contains", "acme")], actions=[
            {"type": "book", "ledger": "", "slot": "posting", "account": "Expenses:Global"},
            {"type": "book", "ledger": "business", "slot": "posting", "account": "Expenses:Ledger"},
        ])
        cls = classify(mktxn(), [rule])
        assert cls.book[("business", "posting")] == "Expenses:Ledger"
        assert cls.book[("", "posting")] == "Expenses:Global"

    def test_classify_does_not_raise_on_hand_built_actions(self):
        cond = (Condition("payee", "contains", "acme"),)
        bad_actions = (
            "skip",
            {"type": "category", "category_id": "4"},
            {"type": "tags", "add": "business"},
            {"type": "book", "ledger": "", "slot": "posting"},
            {"type": "book", "ledger": None, "slot": "posting", "account": "Expenses:X"},
            {"type": "rename", "payee": None},
            {"type": "split"},
            {"type": "skip", "ledger": 3},
        )
        rule = CompiledRuleV2(rule=mkv2(conditions=cond, actions=bad_actions), conditions=cond)
        cls = classify(mktxn(), [rule])
        assert cls.skip is False
        assert cls.payee is None and cls.category_id is None and cls.tags == () and cls.book == {}


class TestBookAccounts:
    LEDGER_BOOK = {"type": "book", "ledger": "business", "slot": "posting", "account": "Expenses:LedgerBook"}
    GLOBAL_BOOK = {"type": "book", "ledger": "", "slot": "posting", "account": "Expenses:GlobalBook"}

    def _book(self, actions, *, txn=None, categories=None, ledger="Business"):
        rule = c2(conditions=[("payee", "contains", "acme")], actions=actions)
        txn = txn or mktxn(category="Software")
        cls = classify(txn, [rule])
        return book_accounts(
            cls, txn, ledger=ledger, categories=categories or {}, fallback_contra="Assets:Fallback",
        )

    def test_the_posting_precedence_chain(self):
        cat = mkcategory(4, account="Expenses:CategoryDefault",
                         ledger_accounts={"business": "Expenses:CategoryLedger"})
        cats = {4: cat}
        category = {"type": "category", "category_id": 4}
        assert self._book([self.LEDGER_BOOK, self.GLOBAL_BOOK, category], categories=cats)[0] == (
            "Expenses:LedgerBook"
        )
        assert self._book([self.GLOBAL_BOOK, category], categories=cats)[0] == "Expenses:GlobalBook"
        assert self._book([category], categories=cats)[0] == "Expenses:CategoryLedger"
        assert self._book([category], categories=cats, ledger="household")[0] == "Expenses:CategoryDefault"
        assert self._book([{"type": "notes", "notes": "x"}])[0] == uncategorized_account("Software")
        assert self._book([{"type": "notes", "notes": "x"}], txn=mktxn(category=""))[0] == (
            "Expenses:Uncategorized"
        )

    def test_a_ledger_book_beats_a_global_book_whatever_their_order_in_the_dict(self):
        cls = Classification(book={("", "posting"): "Expenses:Global", ("acme", "posting"): "Expenses:Ledger"})
        assert book_accounts(cls, mktxn(), ledger="ACME", categories={}, fallback_contra="Assets:X") == (
            "Expenses:Ledger", "Assets:X",
        )

    def test_the_contra_chain(self):
        ledger_contra = {"type": "book", "ledger": "business", "slot": "contra", "account": "Assets:LedgerCard"}
        global_contra = {"type": "book", "ledger": "", "slot": "contra", "account": "Assets:GlobalCard"}
        assert self._book([ledger_contra, global_contra])[1] == "Assets:LedgerCard"
        assert self._book([global_contra])[1] == "Assets:GlobalCard"
        assert self._book([{"type": "notes", "notes": "x"}])[1] == "Assets:Fallback"

    def test_the_ledger_is_compared_without_case(self):
        assert self._book([self.LEDGER_BOOK], ledger="BUSINESS")[0] == "Expenses:LedgerBook"
        cat = mkcategory(4, account="Expenses:Default", ledger_accounts={"business": "Expenses:Biz"})
        assert self._book([{"type": "category", "category_id": 4}], categories={4: cat}, ledger="BuSiness")[0] == (
            "Expenses:Biz"
        )

    def test_money_coming_in_with_no_category_is_income(self):
        """A paycheck no rule knows is not an expense: the fallback follows the
        sign, so an inflow books to Income and an outflow to Expenses."""
        notes = [{"type": "notes", "notes": "x"}]
        pay = mktxn(category="Example Paychecks", amount=2500.00)
        assert self._book(notes, txn=pay)[0] == "Income:Uncategorized:ExamplePaychecks"
        assert self._book(notes, txn=mktxn(category="", amount=40.00))[0] == (
            "Income:Uncategorized"
        )
        spend = mktxn(category="Example Paychecks", amount=-12.50)
        assert self._book(notes, txn=spend)[0] == "Expenses:Uncategorized:ExamplePaychecks"

    def test_a_missing_category_falls_back_to_uncategorized(self):
        assert self._book([{"type": "category", "category_id": 99}], categories={4: mkcategory(4)})[0] == (
            uncategorized_account("Software")
        )

    def test_an_archived_category_still_books(self):
        cat = mkcategory(4, account="Expenses:Old", archived=True)
        assert self._book([{"type": "category", "category_id": 4}], categories={4: cat})[0] == "Expenses:Old"


class TestValidateRuleV2:
    def _fields(self, **kw):
        base = {
            "conditions": [{"field": "description", "op": "contains", "value": "GITHUB"}],
            "actions": [{"type": "rename", "payee": "GitHub"}],
        }
        base.update(kw)
        return base

    def _error(self, fields, category_ids=(4,)):
        with pytest.raises(ValueError) as exc:
            validate_rule_v2(fields, category_ids=category_ids)
        return exc.value

    def test_it_returns_a_complete_normalized_rule(self):
        out = validate_rule_v2(
            self._fields(actions=[
                {"type": "rename", "payee": "  GitHub "},
                {"type": "category", "category_id": 4},
                {"type": "tags", "add": ["Business", "business", "ops/infra"]},
                {"type": "book", "ledger": "Business", "slot": "contra", "account": "Assets:Card"},
                {"type": "skip", "ledger": "Household"},
            ]),
            category_ids={4},
        )
        assert out == {
            "name": "",
            "source": "",
            "priority": 100,
            "enabled": True,
            "origin": "",
            "note": "",
            "hint": False,
            "conditions": [{"field": "description", "op": "contains", "value": "GITHUB"}],
            "actions": [
                {"type": "rename", "payee": "GitHub"},
                {"type": "category", "category_id": 4},
                {"type": "tags", "add": ["business", "ops/infra"]},
                {"type": "book", "ledger": "business", "slot": "contra", "account": "Assets:Card"},
                {"type": "skip", "ledger": "household"},
            ],
        }

    def test_it_does_not_mutate_its_argument(self):
        given = self._fields(actions=[{"type": "tags", "add": ["Business"]}])
        validate_rule_v2(given, category_ids=())
        assert given == self._fields(actions=[{"type": "tags", "add": ["Business"]}])

    def test_a_skip_ledger_defaults_to_everywhere(self):
        out = validate_rule_v2(self._fields(actions=[{"type": "skip"}]), category_ids=())
        assert out["actions"] == [{"type": "skip", "ledger": ""}]

    @pytest.mark.parametrize("key", ["conditions", "actions"])
    def test_a_missing_or_empty_list(self, key):
        fields = self._fields()
        del fields[key]
        assert self._error(fields).field == key
        assert self._error(self._fields(**{key: []})).field == key
        assert self._error(self._fields(**{key: "x"})).field == key

    def test_an_unknown_key(self):
        err = self._error(self._fields(ledger="acme"))
        assert "ledger" in str(err)

    @pytest.mark.parametrize(
        "condition,path",
        [
            ({"field": "nope", "op": "exact", "value": "Zq7"}, "conditions[1].field"),
            ({"field": "type", "op": "contains", "value": "Zq7"}, "conditions[1].op"),
            ({"field": "payee", "op": "exact", "value": "   "}, "conditions[1].value"),
            ({"field": "payee", "op": "exact", "value": "x" * 201}, "conditions[1].value"),
            ({"field": "amount", "op": "gt", "value": "19.999"}, "conditions[1].value"),
            ({"field": "amount", "op": "gt", "value": 5}, "conditions[1].value"),
            # An Arabic-Indic five: `Decimal` reads it, the ASCII-only check must not.
            ({"field": "amount", "op": "gt", "value": "٥"}, "conditions[1].value"),
            ({"field": "amount", "op": "between", "value": {"min": "20", "max": "10"}}, "conditions[1].value"),
            ({"field": "amount", "op": "between", "value": {"min": "1"}}, "conditions[1].value.max"),
            ({"field": "amount", "op": "between", "value": {"min": "x", "max": "2"}}, "conditions[1].value.min"),
            ({"field": "direction", "op": "is", "value": "out"}, "conditions[1].value"),
            ({"field": "payee", "op": "exact", "value": "Zq7", "extra": 1}, "conditions[1]"),
            ("payee:exact:x", "conditions[1]"),
        ],
    )
    def test_a_bad_condition_names_its_path_and_not_its_value(self, condition, path):
        fields = self._fields(conditions=[
            {"field": "description", "op": "contains", "value": "GITHUB"},
            condition,
        ])
        err = self._error(fields)
        assert err.field == path
        if isinstance(condition, dict) and isinstance(condition.get("value"), str) and condition["value"].strip():
            assert condition["value"] not in str(err)

    def test_a_condition_value_is_stored_as_written(self):
        out = validate_rule_v2(
            self._fields(conditions=[
                {"field": "payee", "op": "exact", "value": "  Acme  "},
                {"field": "amount", "op": "between", "value": {"min": "5", "max": "5.00"}},
            ]),
            category_ids=(),
        )
        assert out["conditions"][0]["value"] == "  Acme  "
        assert out["conditions"][1]["value"] == {"min": "5", "max": "5.00"}

    @pytest.mark.parametrize(
        "action,path",
        [
            ({"type": "share"}, "actions[0].type"),
            ({"type": "rename", "payee": ""}, "actions[0].payee"),
            ({"type": "rename", "payee": "x" * 121}, "actions[0].payee"),
            ({"type": "rename", "payee": "a\nb"}, "actions[0].payee"),
            ({"type": "notes", "notes": "x" * 501}, "actions[0].notes"),
            ({"type": "notes", "notes": ""}, "actions[0].notes"),
            ({"type": "category", "category_id": 99}, "actions[0].category_id"),
            ({"type": "category", "category_id": True}, "actions[0].category_id"),
            ({"type": "tags", "add": []}, "actions[0].add"),
            ({"type": "tags", "add": ["ok", "has space"]}, "actions[0].add[1]"),
            ({"type": "book", "ledger": "", "slot": "middle", "account": "Assets:X"}, "actions[0].slot"),
            ({"type": "book", "ledger": "", "slot": "posting"}, "actions[0].account"),
            ({"type": "book", "ledger": 5, "slot": "posting", "account": "Assets:X"}, "actions[0].ledger"),
            ({"type": "skip", "ledger": "", "account": "Assets:X"}, "actions[0]"),
        ],
    )
    def test_a_bad_action_names_its_path(self, action, path):
        assert self._error(self._fields(actions=[action])).field == path

    def test_a_book_account_is_checked_and_not_echoed(self):
        with pytest.raises(InvalidAccountError) as exc:
            validate_rule_v2(
                self._fields(actions=[{"type": "book", "ledger": "", "slot": "posting", "account": "not an account"}]),
                category_ids=(),
            )
        assert exc.value.field == "actions[0].account"
        assert "not an account" not in str(exc.value)

    def test_two_actions_filling_one_slot_are_refused(self):
        err = self._error(self._fields(actions=[
            {"type": "rename", "payee": "A"},
            {"type": "rename", "payee": "B"},
        ]))
        assert err.field == "actions[1]"
        err = self._error(self._fields(actions=[
            {"type": "book", "ledger": "acme", "slot": "posting", "account": "Expenses:A"},
            {"type": "book", "ledger": "ACME", "slot": "posting", "account": "Expenses:B"},
        ]))
        assert err.field == "actions[1]"

    def test_book_and_skip_may_repeat_on_different_ledgers_or_slots(self):
        out = validate_rule_v2(self._fields(actions=[
            {"type": "book", "ledger": "acme", "slot": "posting", "account": "Expenses:A"},
            {"type": "book", "ledger": "acme", "slot": "contra", "account": "Assets:A"},
            {"type": "book", "ledger": "", "slot": "posting", "account": "Expenses:B"},
            {"type": "skip", "ledger": "household"},
            {"type": "skip", "ledger": "other"},
        ]), category_ids=())
        assert len(out["actions"]) == 5

    def test_a_skip_everywhere_takes_no_other_action(self):
        err = self._error(self._fields(actions=[
            {"type": "skip", "ledger": ""},
            {"type": "rename", "payee": "A"},
        ]))
        assert err.field == "actions"

    def test_the_scalar_columns(self):
        assert self._error(self._fields(priority=10000)).field == "priority"
        assert self._error(self._fields(priority=True)).field == "priority"
        assert self._error(self._fields(enabled="false")).field == "enabled"
        assert self._error(self._fields(origin="imported")).field == "origin"
        assert self._error(self._fields(source=3)).field == "source"
        assert self._error(self._fields(name="a\nb")).field == "name"
        out = validate_rule_v2(
            self._fields(name="GitHub", source="monarch-api", priority=5, enabled=0, origin="user", note="n"),
            category_ids=(),
        )
        assert (out["name"], out["source"], out["priority"], out["enabled"], out["origin"], out["note"]) == (
            "GitHub", "monarch-api", 5, False, "user", "n",
        )

    def test_a_validated_rule_compiles_and_matches(self):
        out = validate_rule_v2(self._fields(), category_ids=())
        rule = compile_rule_v2(to_rule_v2({"id": 1, **out}))
        assert matches_v2(rule, mktxn(description="GITHUB SPONSORS"))


class TestConditionsKey:
    def test_stable_under_reordering_of_conditions_and_dict_keys(self):
        a = [
            {"field": "description", "op": "contains", "value": "GITHUB"},
            {"field": "amount", "op": "between", "value": {"min": "1", "max": "2"}},
        ]
        b = [
            {"value": {"max": "2", "min": "1"}, "op": "between", "field": "amount"},
            {"op": "contains", "value": "GITHUB", "field": "description"},
        ]
        assert conditions_key(a) == conditions_key(b)

    def test_condition_objects_and_dicts_agree(self):
        dicts = [{"field": "payee", "op": "exact", "value": "Acme"}]
        assert conditions_key(dicts) == conditions_key([Condition("payee", "exact", "Acme")])

    def test_values_are_kept_as_written(self):
        assert conditions_key([{"field": "payee", "op": "exact", "value": "Acme"}]) != conditions_key(
            [{"field": "payee", "op": "exact", "value": "acme"}]
        )


class TestV1ToV2:
    def test_a_ledger_scoped_posting_rule(self):
        rule = mkrule(id=7, ledger="Acme", source="monarch-api", priority=40, enabled=False,
                      origin="migrated", note="hi")
        assert v1_to_v2(rule) == {
            "id": 7,
            "name": "",
            "source": "monarch-api",
            "priority": 40,
            "enabled": False,
            "origin": "migrated",
            "note": "hi",
            "hint": False,
            "conditions": [{"field": "category", "op": "iexact", "value": "Groceries"}],
            "actions": [{"type": "book", "ledger": "acme", "slot": "posting",
                         "account": "Expenses:Food:Groceries"}],
        }

    def test_a_contra_rule(self):
        out = v1_to_v2(mkrule(field="account", match_kind="exact", match_value="Card",
                              action="contra_account", target="Liabilities:Card"))
        assert out["conditions"] == [{"field": "account", "op": "exact", "value": "Card"}]
        assert out["actions"] == [{"type": "book", "ledger": "", "slot": "contra",
                                   "account": "Liabilities:Card"}]

    def test_a_global_and_a_ledger_skip(self):
        assert v1_to_v2(mkrule(action="skip", target=""))["actions"] == [{"type": "skip", "ledger": ""}]
        assert v1_to_v2(mkrule(action="skip", target="", ledger="Personal"))["actions"] == [
            {"type": "skip", "ledger": "personal"}
        ]

    def test_a_seed_becomes_a_category_rule(self):
        seed = mkrule(id=60, origin="seed", priority=900, match_value="Groceries")
        out = v1_to_v2(seed, category_id=3)
        assert out["actions"] == [{"type": "category", "category_id": 3}]
        assert out["conditions"] == [{"field": "category", "op": "iexact", "value": "Groceries"}]
        assert (out["origin"], out["priority"], out["source"]) == ("seed", 900, "")

    def test_a_seed_without_its_category_is_refused(self):
        with pytest.raises(ValueError):
            v1_to_v2(mkrule(origin="seed"))

    def test_a_category_for_a_rule_that_is_not_a_seed_is_refused(self):
        with pytest.raises(ValueError):
            v1_to_v2(mkrule(origin="user"), category_id=3)

    @pytest.mark.parametrize("field_name", FIELDS)
    def test_every_v1_field_maps_to_a_rule_that_validates(self, field_name):
        out = v1_to_v2(mkrule(field=field_name, ledger="Acme"))
        fields = {k: v for k, v in out.items() if k != "id"}
        assert validate_rule_v2(fields, category_ids=()) == fields


# -----------------------------------------------------------------------------
# Equivalence: v1 rules through v1_to_v2 book what v1 booked
# -----------------------------------------------------------------------------

FALLBACK_CONTRA = "Assets:Fallback"
RUN_LEDGERS = ("acme", "ACME", "personal", "other")
RUN_SOURCES = ("monarch-api", "monarch-csv")

GEN_VALUES = {
    "category": ["Software", "software", "Rent", "Groceries"],
    "account": ["Acme Checking", "acme checking", "Card"],
    "payee": ["GitHub", "github", "Cafe"],
    "notes": ["reimbursed", "Reimbursed"],
    "tag": ["Business", "business", "Personal"],
}
GEN_TARGETS = ["Expenses:A", "Expenses:B", "Assets:Card", "Income:X", "Liabilities:Loan"]


def v1_booking(rules: list[Rule], txn, ledger: str, source: str):
    """What v1 books: `load_rules_for_run`'s scope (ledger folded), then resolve.

    The fallbacks are the CSV path's (`importers/__init__`): a slug for a
    category, the bare account for none, and the file's contra account.
    """
    scoped = [
        c for c in compile_rules(rules)
        if c.rule.enabled
        and (c.rule.ledger == "" or c.rule.ledger.lower() == ledger.lower())
        and c.rule.source in ("", source)
    ]
    scoped.sort(key=sort_key)
    res = resolve(txn, scoped)
    if res.skip:
        return "skip"
    if res.posting_account is not None:
        posting = res.posting_account
    elif txn.category:
        posting = uncategorized_account(txn.category)
    else:
        posting = "Expenses:Uncategorized"
    contra = res.contra_account if res.contra_account is not None else FALLBACK_CONTRA
    return posting, contra


def v2_booking(rules: list[Rule], txn, ledger: str, source: str, *, seed_category_ids=None, categories=None):
    converted = []
    for r in rules:
        if r.origin == "seed":
            converted.append(to_rule_v2(v1_to_v2(r, category_id=seed_category_ids[r.target])))
        else:
            converted.append(to_rule_v2(v1_to_v2(r)))
    compiled, dropped = compile_rules_v2_reporting(converted)
    assert dropped == []
    cls = classify(txn, rules_v2_in_scope(compiled, source))
    if skipped_in(cls, ledger):
        return "skip"
    return book_accounts(
        cls, txn, ledger=ledger, categories=categories or {}, fallback_contra=FALLBACK_CONTRA,
    )


def random_v1_rules(rng: random.Random, *, start_id: int = 1) -> list[Rule]:
    rules = []
    for offset in range(rng.randint(0, 8)):
        field_name = rng.choice(FIELDS)
        kind = rng.choice(MATCH_KINDS)
        value = rng.choice(GEN_VALUES[field_name])
        if kind == "contains":
            value = value[: rng.randint(1, len(value))]
        action = rng.choice(["posting_account", "posting_account", "contra_account", "skip"])
        rules.append(Rule(
            id=start_id + offset,
            ledger=rng.choice(["", "", "acme", "Acme", "personal"]),
            source=rng.choice(["", "", "monarch-api", "monarch-csv"]),
            field=field_name,
            match_kind=kind,
            match_value=value,
            action=action,
            target="" if action == "skip" else rng.choice(GEN_TARGETS),
            priority=rng.choice([10, 50, 100, 100, 200]),
            enabled=rng.random() > 0.15,
            origin=rng.choice(["user", "migrated", ""]),
            note="",
        ))
    return rules


def random_txn(rng: random.Random):
    return mktxn(
        category=rng.choice(GEN_VALUES["category"] + ["Other", ""]),
        account_name=rng.choice(GEN_VALUES["account"] + [""]),
        payee=rng.choice(GEN_VALUES["payee"]),
        notes=rng.choice(GEN_VALUES["notes"] + [""]),
        tags=rng.sample(GEN_VALUES["tag"], rng.randint(0, 2)),
    )


def seed_rows(*, start_id: int) -> list[Rule]:
    return [
        dataclasses.replace(r, origin="seed")
        for r in migrated_rules(MONARCH_CATEGORY_MAP, priority=900, start_id=start_id)
    ]


def seed_categories() -> tuple[dict[str, int], dict[int, Category]]:
    """One category per distinct seed target, as the migration creates them."""
    ids: dict[str, int] = {}
    categories: dict[int, Category] = {}
    for target in dict.fromkeys(MONARCH_CATEGORY_MAP.values()):
        cid = len(ids) + 1
        group, name, kind = derive_from_account(target)
        ids[target] = cid
        categories[cid] = Category(
            id=cid, name=name, group_name=group, kind=kind, account=target,
            archived=False, origin="seed",
        )
    return ids, categories


def seed_shadow(rules, by_id, txn, ledger):
    """The first user posting rule a seed shadowed in v1's run, or None."""
    scoped = [
        c for c in compile_rules(rules)
        if c.rule.enabled and (c.rule.ledger == "" or c.rule.ledger.lower() == ledger.lower())
    ]
    scoped.sort(key=sort_key)
    res = resolve(txn, scoped)
    if res.skip:
        return None
    posting = next((h for h in res.hits if h.action == "posting_account"), None)
    if posting is None or by_id[posting.rule_id].origin != "seed":
        return None
    for compiled in scoped:
        stored = compiled.rule
        if stored.origin != "seed" and stored.action == "posting_account" and matches(compiled, txn):
            return stored
    return None


class TestV2EquivalenceWithV1:
    """`book_accounts(classify(v1_to_v2(rules)))` books what v1 booked."""

    def test_a_generated_sweep(self):
        rng = random.Random(20261212)
        compared = 0
        skips = 0
        for _ in range(300):
            rules = random_v1_rules(rng)
            for _ in range(6):
                txn = random_txn(rng)
                for ledger in RUN_LEDGERS:
                    for source in RUN_SOURCES:
                        expected = v1_booking(rules, txn, ledger, source)
                        got = v2_booking(rules, txn, ledger, source)
                        assert got == expected, (
                            f"ledger={ledger!r} source={source!r} txn={txn!r} rules={rules!r}"
                        )
                        compared += 1
                        skips += expected == "skip"
        assert compared == 300 * 6 * len(RUN_LEDGERS) * len(RUN_SOURCES)
        assert skips > 0

    def test_a_ledger_skip_after_a_filled_posting_slot(self):
        """v1 ended that ledger's pass; v2 only fills `skip:<ledger>`, and the
        caller asks `skipped_in` first, so the answer is the same."""
        rules = [
            mkrule(id=1, priority=10, match_value="Software", target="Expenses:Software"),
            mkrule(id=2, priority=20, ledger="Acme", field="payee", match_value="GitHub",
                   action="skip", target=""),
        ]
        txn = mktxn(category="Software", payee="GitHub")
        assert v1_booking(rules, txn, "acme", "monarch-api") == "skip"
        assert v2_booking(rules, txn, "acme", "monarch-api") == "skip"
        assert v2_booking(rules, txn, "personal", "monarch-api") == ("Expenses:Software", FALLBACK_CONTRA)

    def test_a_global_rule_ahead_of_a_ledger_rule_for_the_same_slot(self):
        rules = [
            mkrule(id=1, priority=10, match_value="Software", target="Expenses:Global"),
            mkrule(id=2, priority=50, ledger="acme", match_value="Software", target="Expenses:Acme"),
            mkrule(id=3, priority=5, ledger="personal", match_value="Software", target="Expenses:Personal"),
        ]
        txn = mktxn(category="Software")
        for ledger in RUN_LEDGERS:
            assert v2_booking(rules, txn, ledger, "monarch-api") == v1_booking(rules, txn, ledger, "monarch-api")
        assert v2_booking(rules, txn, "acme", "monarch-api")[0] == "Expenses:Global"
        assert v2_booking(rules, txn, "personal", "monarch-api")[0] == "Expenses:Personal"

    @pytest.mark.parametrize("map_name", sorted(CATEGORY_MAPS))
    def test_the_case_collision_shape_v1_pins(self, map_name):
        rules = migrated_rules(CATEGORY_MAPS[map_name], priority=100, start_id=1)
        for category in CATEGORIES:
            txn = mktxn(category=category)
            assert v2_booking(rules, txn, "acme", "monarch-api") == v1_booking(
                rules, txn, "acme", "monarch-api"
            ), category

    def test_seeds_diverge_only_in_the_reported_seed_shadow_shape(self):
        """A user posting rule ordered after the seed that filled v1's slot.

        In v1 the seed (priority 900) won; in v2 a `book` beats a category
        whatever the priority. The shape is the user rule sorting after the
        seed by `(priority, id)`, so a priority of exactly 900 with a higher id
        is in it too, not only priorities above 900.
        """
        seed_ids, categories = seed_categories()
        seeds = seed_rows(start_id=100)
        seed_names = list(MONARCH_CATEGORY_MAP)[:8]
        rng = random.Random(9001)
        diverged = 0
        diverged_at_900 = 0
        for _ in range(200):
            users = []
            for offset in range(rng.randint(1, 5)):
                action = rng.choice(["posting_account", "posting_account", "contra_account", "skip"])
                users.append(Rule(
                    id=rng.choice([1, 5000]) + offset,
                    ledger=rng.choice(["", "acme"]),
                    source="",
                    field="category",
                    match_kind="iexact",
                    match_value=rng.choice(seed_names),
                    action=action,
                    target="" if action == "skip" else rng.choice(GEN_TARGETS),
                    priority=rng.choice([100, 900, 950]),
                    enabled=True,
                    origin="user",
                    note="",
                ))
            rules = users + seeds
            by_id = {r.id: r for r in rules}
            for category in seed_names + ["Not Seeded"]:
                txn = mktxn(category=category)
                for ledger in ("acme", "personal"):
                    expected = v1_booking(rules, txn, ledger, "monarch-api")
                    got = v2_booking(rules, txn, ledger, "monarch-api",
                                     seed_category_ids=seed_ids, categories=categories)
                    shadow = seed_shadow(rules, by_id, txn, ledger)
                    if got == expected:
                        assert shadow is None, (category, ledger, rules)
                        continue
                    diverged += 1
                    diverged_at_900 += shadow is not None and shadow.priority == 900
                    assert shadow is not None, (category, ledger, rules, expected, got)
                    assert got == (shadow.target, expected[1])
        assert diverged > 0
        assert diverged_at_900 > 0


class TestTheV1RowShape:
    """`rule_v2_as_v1_dict`, the reader behind `config_store`'s dict views."""

    def test_a_migrated_row_reads_back_as_the_v1_row(self):
        rule = Rule(
            id=9, ledger="Acme", source="monarch-api", field="category",
            match_kind="iexact", match_value="Software", action="contra_account",
            target="Assets:Card", priority=100, enabled=True, origin="user", note="",
        )
        stored = {**v1_to_v2(rule), "created_at": "t", "updated_at": "t"}
        assert rule_v2_as_v1_dict(stored) == {
            "id": 9, "ledger": "acme", "source": "monarch-api", "field": "category",
            "match_kind": "iexact", "match_value": "Software", "action": "contra_account",
            "target": "Assets:Card", "priority": 100, "enabled": True, "origin": "user",
            "note": "", "created_at": "t", "updated_at": "t",
        }

    def test_a_rule_the_v1_view_cannot_show_is_none(self):
        assert rule_v2_as_v1_dict({
            "id": 1, "name": "", "source": "", "priority": 900, "enabled": True,
            "origin": "seed", "note": "",
            "conditions": [{"field": "category", "op": "iexact", "value": "Software"}],
            "actions": [{"type": "category", "category_id": 1}],
        }) is None


# -----------------------------------------------------------------------------
# Splits in rules
# -----------------------------------------------------------------------------

BUSINESS_HALF = [{"percent": "50", "tags": ["business"]}, {"rest": True}]
SPLIT_ROUTES = [
    {"ledger": "household", "takes": "all", "tag": "", "default_contra": ""},
    {"ledger": "studio", "takes": "tagged", "tag": "business",
     "default_contra": "Equity:Owner-Contributions"},
]
SPLIT_LEDGERS = ["household", "studio"]


def split_categories():
    return {
        4: mkcategory(4, name="Phone", group_name="Utilities", account="Expenses:Utilities:Phone",
                      ledger_accounts={"studio": "Expenses:Phone"}),
        5: mkcategory(5, name="Groceries", group_name="Food", account="Expenses:Food:Groceries"),
        6: mkcategory(6, name="Supplies", group_name="Home", account="Expenses:Home:Supplies"),
    }


def phone_rule(*, id=1, priority=100, parts=None, hint=False, origin="user", extra=()):
    return c2(
        id=id, priority=priority, hint=hint, origin=origin,
        conditions=[("payee", "contains", "phone")],
        actions=[{"type": "category", "category_id": 4},
                 {"type": "split", "parts": parts or BUSINESS_HALF}, *extra],
    )


class TestSplitAction:
    def _fields(self, actions, **kw):
        return {
            "conditions": [{"field": "description", "op": "contains", "value": "PHONE"}],
            "actions": actions,
            **kw,
        }

    def test_it_validates_with_the_split_checks_and_normalizes(self):
        out = validate_rule_v2(self._fields([{"type": "split", "parts": [
            {"percent": "50", "tags": ["Business", "business"], "category_id": 4},
            {"rest": True, "skip_ledgers": ["Studio"]},
        ]}]), category_ids={4})
        assert out["actions"] == [{"type": "split", "parts": [
            {"percent": "50", "category_id": 4, "tags": ["business"]},
            {"rest": True, "skip_ledgers": ["studio"]},
        ]}]

    def test_a_part_error_names_its_path_inside_the_action(self):
        cases = [
            ([{"percent": "50", "tags": ["x"]}, {"percent": "1.234", "tags": ["y"]}, {"rest": True}],
             "actions[0].parts[1].percent"),
            ([{"percent": "50", "category_id": 99}, {"rest": True}], "actions[0].parts[0].category_id"),
            ([{"percent": "50", "tags": ["x"]}], "actions[0].parts"),
            ("50%", "actions[0].parts"),
        ]
        for parts, field in cases:
            with pytest.raises(ValueError) as exc:
                validate_rule_v2(self._fields([{"type": "split", "parts": parts}]), category_ids={4})
            assert exc.value.field == field, (parts, exc.value)
            assert "1.234" not in str(exc.value)
        with pytest.raises(ValueError) as exc:
            validate_rule_v2(self._fields([{"type": "split"}]), category_ids={4})
        assert exc.value.field == "actions[0].parts"

    def test_two_split_actions_in_one_rule_are_refused(self):
        with pytest.raises(ValueError) as exc:
            validate_rule_v2(self._fields([
                {"type": "split", "parts": BUSINESS_HALF},
                {"type": "split", "parts": BUSINESS_HALF},
            ]), category_ids=set())
        assert exc.value.field == "actions[1]"

    def test_a_rule_with_a_split_cannot_be_a_hint(self):
        with pytest.raises(ValueError) as exc:
            validate_rule_v2(
                self._fields([{"type": "split", "parts": BUSINESS_HALF}], hint=True),
                category_ids=set(),
            )
        assert exc.value.field == "hint"
        # The same rule, firm, is fine.
        assert validate_rule_v2(
            self._fields([{"type": "split", "parts": BUSINESS_HALF}]), category_ids=set(),
        )["hint"] is False

    def test_a_stored_split_the_checks_refuse_drops_the_rule_at_compile(self):
        good = mkv2(id=1, conditions=[("payee", "contains", "phone")],
                    actions=[{"type": "split", "parts": BUSINESS_HALF}])
        bad = mkv2(id=2, conditions=[("payee", "contains", "phone")],
                   actions=[{"type": "split", "parts": [{"rest": True}, {"rest": True}]}])
        compiled, dropped = compile_rules_v2_reporting([good, bad])
        assert [c.id for c in compiled] == [1]
        assert dropped == [2]

    def test_the_split_slot_is_first_fill_wins(self):
        other = [{"percent": "25", "tags": ["business"]}, {"rest": True}]
        rules = [phone_rule(id=1, priority=10), phone_rule(id=2, priority=20, parts=other)]
        cls = classify(mktxn(payee="Example Phone Co"), rules)
        assert [(part.kind, part.value, part.tags) for part in cls.splits] == [
            ("percent", Decimal("50"), ("business",)), ("rest", None, ()),
        ]
        assert SlotHit(1, "split", BUSINESS_HALF) in cls.hits
        assert not any(hit.rule_id == 2 and hit.slot == "split" for hit in cls.hits)

    def test_a_hints_split_is_ignored_and_a_later_firm_split_fills_the_slot(self):
        later = [{"percent": "30", "tags": ["business"]}, {"rest": True}]
        for hint_rule in (phone_rule(id=1, priority=10, hint=True),
                          phone_rule(id=1, priority=10, origin="seed")):
            cls = classify(mktxn(payee="Example Phone Co"), [hint_rule])
            assert cls.splits == ()
            # Its other actions still apply.
            assert cls.category_id == 4
            assert not any(hit.slot == "split" for hit in cls.hits)

            cls = classify(
                mktxn(payee="Example Phone Co"),
                [hint_rule, phone_rule(id=2, priority=20, parts=later)],
            )
            assert cls.splits[0].value == Decimal("30")
            assert SlotHit(2, "split", later) in cls.hits

    def test_a_skip_everywhere_clears_a_split(self):
        rules = [
            phone_rule(id=1, priority=10),
            c2(id=2, priority=20, conditions=[("payee", "contains", "phone")],
               actions=[{"type": "skip", "ledger": ""}]),
        ]
        cls = classify(mktxn(payee="Example Phone Co"), rules)
        assert cls.skip is True and cls.splits == ()


class TestRuleTestReportSplits:
    def _report(self, rules, *, amount="-80.00", **kw):
        from istota.money.core.rules import rule_test_report, rule_test_transaction

        txn = rule_test_transaction({"payee": "Example Phone Co", "amount": amount})
        return rule_test_report(
            txn, rules, categories=split_categories(), ledger="household", dropped=[],
            routes=SPLIT_ROUTES, ledgers=SPLIT_LEDGERS, **kw,
        )

    def test_each_ledger_shows_its_share_of_the_amount(self):
        report = self._report([phone_rule()])
        assert report["classification"]["splits"] == BUSINESS_HALF
        shares = report["shares"]
        assert shares["amount"] == "-80.00"
        assert shares["amount_assumed"] is False
        assert shares["split_unfit"] is False
        by_ledger = {entry["ledger"]: entry for entry in shares["ledgers"]}
        assert by_ledger["household"]["postings"] == [
            {"account": "Expenses:Utilities:Phone", "amount": "80.00"},
        ]
        assert by_ledger["household"]["amount"] == "80.00"
        assert by_ledger["studio"]["postings"] == [{"account": "Expenses:Phone", "amount": "40.00"}]
        assert by_ledger["studio"]["amount"] == "40.00"
        # The contra is the import's unless a rule booked one, as `booking` says.
        assert by_ledger["studio"]["contra"] is None
        assert by_ledger["studio"]["contra_source"] == "import_default"

    def test_a_test_with_no_amount_is_figured_on_a_made_up_one(self):
        report = self._report([phone_rule()], amount="0")
        shares = report["shares"]
        assert shares["amount_assumed"] is True
        assert shares["amount"] == "-100.00"
        by_ledger = {entry["ledger"]: entry for entry in shares["ledgers"]}
        assert by_ledger["studio"]["amount"] == "50.00"

    def test_a_book_posting_merges_every_part_in_its_ledger_only(self):
        parts = [
            {"amount": "20.00", "category_id": 5},
            {"amount": "10.00", "category_id": 6, "tags": ["business"]},
            {"rest": True, "tags": ["business"]},
        ]
        book = {"type": "book", "ledger": "household", "slot": "posting",
                "account": "Expenses:Household:Mixed"}
        report = self._report([phone_rule(parts=parts, extra=[book])])
        by_ledger = {entry["ledger"]: entry for entry in report["shares"]["ledgers"]}
        assert by_ledger["household"]["postings"] == [
            {"account": "Expenses:Household:Mixed", "amount": "80.00"},
        ]
        assert by_ledger["studio"]["postings"] == [
            {"account": "Expenses:Home:Supplies", "amount": "10.00"},
            {"account": "Expenses:Phone", "amount": "50.00"},
        ]
        assert by_ledger["studio"]["amount"] == "60.00"

    def test_a_split_that_does_not_fit_says_so_and_shows_no_ledger(self):
        parts = [{"amount": "90.00", "tags": ["business"]}, {"rest": True}]
        shares = self._report([phone_rule(parts=parts)])["shares"]
        assert shares["split_unfit"] is True
        assert shares["ledgers"] == []

    def test_an_unsplit_classification_books_the_whole_where_it_routes(self):
        rule = c2(conditions=[("payee", "contains", "phone")],
                  actions=[{"type": "category", "category_id": 4}])
        shares = self._report([rule])["shares"]
        assert [entry["ledger"] for entry in shares["ledgers"]] == ["household"]
        assert shares["ledgers"][0]["postings"] == [
            {"account": "Expenses:Utilities:Phone", "amount": "80.00"},
        ]

    def test_the_trace_says_a_hints_split_was_ignored(self):
        report = self._report([phone_rule(hint=True)])
        (line,) = report["trace"]
        assert line["slots"] == [
            {"slot": "category", "outcome": "applied", "shadowed_by": None},
            {"slot": "split", "outcome": "ignored", "shadowed_by": None, "reason": "hint"},
        ]
        assert line["outcome"] == "partly_applied"
        assert report["classification"]["splits"] == []

    def test_a_second_split_rule_is_traced_as_shadowed(self):
        other = [{"percent": "25", "tags": ["business"]}, {"rest": True}]
        report = self._report([phone_rule(id=1, priority=10), phone_rule(id=2, priority=20, parts=other)])
        second = report["trace"][1]
        assert {"slot": "split", "outcome": "shadowed", "shadowed_by": 1} in second["slots"]

    def test_without_routes_there_are_no_shares(self):
        from istota.money.core.rules import rule_test_report, rule_test_transaction

        txn = rule_test_transaction({"payee": "Example Phone Co", "amount": "-80.00"})
        report = rule_test_report(
            txn, [phone_rule()], categories=split_categories(), ledger="household", dropped=[],
        )
        assert report["shares"] is None
