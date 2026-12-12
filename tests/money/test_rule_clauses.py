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


class TestMessages:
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
