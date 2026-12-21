"""The `--when` / `--then` grammar shared by `istota money rules` and the skill."""

from __future__ import annotations

import pytest

from istota.money import rule_clauses
from istota.money.core.categories import Category


def _category(cid, name, group=""):
    return Category(
        id=cid, name=name, group_name=group, kind="expense",
        account="Expenses:X", archived=False, origin="user",
    )


CATEGORIES = [
    _category(1, "Insurance", "Health"),
    _category(2, "Insurance", "Housing"),
    _category(3, "Groceries", "Food"),
    _category(4, "A › B", "Deep"),
]


class TestWhen:
    def test_the_value_keeps_its_own_colons_and_spaces(self):
        assert rule_clauses.parse_when("payee:exact: Acme: Inc ", 0) == {
            "field": "payee", "op": "exact", "value": " Acme: Inc ",
        }

    def test_between_takes_a_range(self):
        assert rule_clauses.parse_when("amount:between: 10 ..20.5", 0)["value"] == {
            "min": "10", "max": "20.5",
        }

    def test_too_few_parts_names_the_condition(self):
        with pytest.raises(ValueError) as exc:
            rule_clauses.parse_when("description-GITHUB", 2)
        assert exc.value.field == "conditions[2]"


class TestThen:
    @pytest.mark.parametrize("text, action", [
        ("skip", {"type": "skip", "ledger": ""}),
        ("skip:Business", {"type": "skip", "ledger": "Business"}),
        ("rename:Acme: The Store", {"type": "rename", "payee": "Acme: The Store"}),
        ("notes:Annual", {"type": "notes", "notes": "Annual"}),
        ("tags:a, b", {"type": "tags", "add": ["a", "b"]}),
        ("book:posting:Expenses:A:B",
         {"type": "book", "ledger": "", "slot": "posting", "account": "Expenses:A:B"}),
        ("book:biz:contra:Liabilities:Visa",
         {"type": "book", "ledger": "biz", "slot": "contra", "account": "Liabilities:Visa"}),
        # A ledger that happens to be called "posting" is still read as one,
        # because an account never starts with a lowercase slot name.
        ("book:posting:contra:Assets:Cash",
         {"type": "book", "ledger": "posting", "slot": "contra", "account": "Assets:Cash"}),
        ("category:Food › Groceries", {"type": "category", "category_id": 3}),
    ])
    def test_each_shape(self, text, action):
        assert rule_clauses.parse_then(text, 0, CATEGORIES) == action

    def test_an_unknown_type(self):
        with pytest.raises(ValueError) as exc:
            rule_clauses.parse_then("launch:x", 1, CATEGORIES)
        assert exc.value.field == "actions[1].type"

    def test_a_book_without_a_slot(self):
        with pytest.raises(ValueError) as exc:
            rule_clauses.parse_then("book:Expenses:X", 0, CATEGORIES)
        assert "posting|contra" in str(exc.value)


class TestCategoryLabels:
    def test_the_full_label_wins_over_a_name(self):
        assert rule_clauses.resolve_category("deep > a > b", CATEGORIES) == 4

    def test_a_unique_name_alone(self):
        assert rule_clauses.resolve_category("GROCERIES", CATEGORIES) == 3

    def test_an_ambiguous_name_lists_the_ids(self):
        with pytest.raises(ValueError, match=r"ids 1, 2"):
            rule_clauses.resolve_category("insurance", CATEGORIES)

    def test_nothing_matches(self):
        with pytest.raises(ValueError, match="no category"):
            rule_clauses.resolve_category("Rockets", CATEGORIES)


class TestSplitPart:
    @pytest.mark.parametrize("text, part", [
        ("50%", {"percent": "50"}),
        (" 33.33 % ;tags=business, travel", {"percent": "33.33", "tags": ["business", "travel"]}),
        ("40.00;category=Food › Groceries", {"amount": "40.00", "category_id": 3}),
        ("rest;category=food > groceries", {"rest": True, "category_id": 3}),
        ("REST; skip=studio,household", {"rest": True, "skip_ledgers": ["studio", "household"]}),
        ("12.50;category=2", {"amount": "12.50", "category_id": 2}),
        # A label with a colon of its own is not a key: only `=` separates.
        ("rest;category=Deep › A › B;tags=x", {"rest": True, "category_id": 4, "tags": ["x"]}),
    ])
    def test_each_shape(self, text, part):
        assert rule_clauses.parse_split_part(text, 0, CATEGORIES) == part

    def test_the_parts_validate_as_a_split(self):
        from istota.money.core.splits import validate_parts

        parts = [
            rule_clauses.parse_split_part(text, i, CATEGORIES)
            for i, text in enumerate(["50%;tags=business", "rest"])
        ]
        assert validate_parts(parts, category_ids={1, 2, 3, 4}) == [
            {"percent": "50", "tags": ["business"]}, {"rest": True},
        ]

    @pytest.mark.parametrize("text, field", [
        ("", "splits[2]"),
        (";tags=a", "splits[2]"),
        ("50%;colour=Secret-Value", "splits[2]"),
        ("50%;tags", "splits[2]"),
        ("50%;tags=a;tags=b", "splits[2]"),
        ("50%;category=Secret Rockets", "splits[2].category_id"),
        ("50%;category=insurance", "splits[2].category_id"),
    ])
    def test_a_refusal_names_the_part_and_never_the_value(self, text, field):
        with pytest.raises(ValueError) as exc:
            rule_clauses.parse_split_part(text, 2, CATEGORIES)
        assert exc.value.field == field
        assert "Secret" not in str(exc.value)
        assert rule_clauses.clause_message(
            exc.value, when=False, then=False, splits=True,
        ).startswith("--split 3: ")


class TestMessages:
    def test_a_split_path_reads_as_its_flag_only_when_asked(self):
        exc = ValueError("a percent is at most 100")
        exc.field = "splits[1].percent"
        assert rule_clauses.clause_message(exc, splits=True) == (
            "--split 2: a percent is at most 100"
        )
        assert rule_clauses.clause_message(exc) == "a percent is at most 100"
        whole = ValueError("a split needs at least two parts")
        whole.field = "splits"
        assert rule_clauses.clause_message(whole, splits=True) == (
            "--split: a split needs at least two parts"
        )

    def test_a_path_becomes_the_clause_position(self):
        exc = ValueError("the value must be non-empty text")
        exc.field = "conditions[1].value"
        assert rule_clauses.clause_message(exc) == (
            "--when 2: the value must be non-empty text"
        )

    def test_a_path_not_from_clauses_is_left_alone(self):
        exc = ValueError("bad")
        exc.field = "actions[0].account"
        assert rule_clauses.clause_message(exc, then=False) == "bad"

    def test_a_path_into_a_split_actions_parts_names_the_part(self):
        exc = ValueError("a percent is at most 100")
        exc.field = "actions[1].parts[0].percent"
        assert rule_clauses.clause_message(exc) == (
            "--then 2, part 1: a percent is at most 100"
        )


class TestSplitAction:
    def test_parts_are_separated_by_a_bar(self):
        assert rule_clauses.parse_then(
            "split:50%;tags=business|rest;category=Food › Groceries", 0, CATEGORIES,
        ) == {"type": "split", "parts": [
            {"percent": "50", "tags": ["business"]},
            {"rest": True, "category_id": 3},
        ]}

    def test_the_parts_validate_as_a_rule_action(self):
        from istota.money.core.rules import validate_rule_v2

        action = rule_clauses.parse_then("split:40.00;skip=studio|rest", 0, CATEGORIES)
        clean = validate_rule_v2(
            {"source": "", "conditions": [{"field": "payee", "op": "exact", "value": "x"}],
             "actions": [action]},
            category_ids={1, 2, 3, 4},
        )
        assert clean["actions"] == [{"type": "split", "parts": [
            {"amount": "40.00", "skip_ledgers": ["studio"]}, {"rest": True},
        ]}]

    @pytest.mark.parametrize("text, field, where", [
        ("split:", "actions[1].parts[0]", "--then 2, part 1: "),
        ("split:50%|;tags=Secret", "actions[1].parts[1]", "--then 2, part 2: "),
        ("split:rest|50%;colour=Secret", "actions[1].parts[1]", "--then 2, part 2: "),
        ("split:rest;category=Secret Rockets|50%", "actions[1].parts[0].category_id",
         "--then 2, part 1: "),
    ])
    def test_a_refusal_names_the_action_and_part_and_never_the_value(self, text, field, where):
        with pytest.raises(ValueError) as exc:
            rule_clauses.parse_then(text, 1, CATEGORIES)
        assert exc.value.field == field
        message = rule_clauses.clause_message(exc.value)
        assert message.startswith(where)
        assert "Secret" not in message


class TestRuleSummary:
    def test_a_split_reads_as_its_count_of_parts(self):
        rule = {
            "id": 7,
            "conditions": [{"field": "description", "op": "contains", "value": "VERIZON"}],
            "actions": [
                {"type": "category", "category_id": 3},
                {"type": "split", "parts": [{"percent": "50"}, {"rest": True}]},
            ],
        }
        summary = rule_clauses.rule_summary(rule)
        assert summary == "rule id=7 conditions=description actions=category,split(2)"
        assert "50" not in summary
