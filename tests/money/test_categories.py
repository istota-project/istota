"""Tests for money.core.categories — the pure category and tag helpers."""

from __future__ import annotations

import pytest

from istota.money.config_store import InvalidAccountError
from istota.money.core import categories as cats
from istota.money.core.categories import Category


def _category(**overrides) -> Category:
    fields = {
        "id": 1, "name": "Software", "group_name": "Business", "kind": "expense",
        "account": "Expenses:Business:Software", "archived": False,
        "origin": "user", "ledger_accounts": {},
    }
    fields.update(overrides)
    return Category(**fields)


class TestDeriveFromAccount:
    def test_a_two_segment_account_has_no_group(self):
        assert cats.derive_from_account("Expenses:Shopping") == ("", "Shopping", "expense")

    def test_a_three_segment_account_is_group_and_name(self):
        assert cats.derive_from_account("Expenses:Food:Groceries") == (
            "Food", "Groceries", "expense",
        )

    def test_a_four_segment_account_keeps_every_segment_below_the_group(self):
        """Dropping the middle segment would collide `A:X:Leaf` with `A:Y:Leaf`."""
        assert cats.derive_from_account("Expenses:Business:Software:Cloud") == (
            "Business", "Software › Cloud", "expense",
        )

    @pytest.mark.parametrize("account,kind", [
        ("Expenses:Fees", "expense"),
        ("Income:Salary", "income"),
        ("Equity:Transfers", "transfer"),
        ("Liabilities:CreditCard", "transfer"),
        ("Assets:Prepaid", "transfer"),
    ])
    def test_the_kind_comes_from_the_root(self, account, kind):
        assert cats.derive_from_account(account)[2] == kind

    @pytest.mark.parametrize("value", ["Expenses", "", "expenses:food", "Expenses:Food Drink"])
    def test_a_value_that_is_not_an_account_is_refused(self, value):
        with pytest.raises(ValueError):
            cats.derive_from_account(value)


class TestSuggestAccount:
    def test_expense_with_a_group(self):
        assert cats.suggest_account("expense", "Business", "Software") == (
            "Expenses:Business:Software"
        )

    def test_income_without_a_group(self):
        assert cats.suggest_account("income", "", "Consulting") == "Income:Consulting"

    def test_each_component_is_slugged(self):
        assert cats.suggest_account("expense", "Food & Drink", "coffee shops") == (
            "Expenses:FoodDrink:Coffeeshops"
        )

    def test_a_transfer_has_no_suggestion(self):
        assert cats.suggest_account("transfer", "", "Credit Card Payment") is None

    @pytest.mark.parametrize("account", [
        "Expenses:Shopping",
        "Expenses:Food:Groceries",
        "Income:Business:Consulting:Retainer",
    ])
    def test_a_derived_category_suggests_its_own_account(self, account):
        group, name, kind = cats.derive_from_account(account)
        assert cats.suggest_account(kind, group, name) == account


class TestAccountFor:
    def test_no_override_is_the_default_account(self):
        assert cats.account_for(_category(), "household") == "Expenses:Business:Software"

    def test_an_override_wins_for_its_ledger(self):
        category = _category(ledger_accounts={"business": "Expenses:Biz:Software"})
        assert cats.account_for(category, "business") == "Expenses:Biz:Software"
        assert cats.account_for(category, "household") == "Expenses:Business:Software"

    def test_the_ledger_compares_without_case(self):
        category = _category(ledger_accounts={"business": "Expenses:Biz:Software"})
        assert cats.account_for(category, "Business") == "Expenses:Biz:Software"


class TestCategoryLabel:
    def test_group_and_name(self):
        assert cats.category_label(_category()) == "Business › Software"

    def test_name_alone_without_a_group(self):
        assert cats.category_label(_category(group_name="")) == "Software"


VALID_CATEGORY = {
    "name": "Software", "group_name": "Business", "kind": "expense",
    "account": "Expenses:Business:Software",
}


class TestValidateCategoryFields:
    def test_a_complete_category_is_returned_normalized(self):
        clean = cats.validate_category_fields({
            **VALID_CATEGORY, "name": "  Software ", "ledger_accounts": {
                "Business": "Expenses:Biz:Software",
            },
        })
        assert clean["name"] == "Software"
        assert clean["group_name"] == "Business"
        assert clean["archived"] is False
        assert clean["sort"] == 0
        assert clean["note"] == ""
        assert clean["ledger_accounts"] == {"business": "Expenses:Biz:Software"}

    @pytest.mark.parametrize("field,value", [
        ("name", ""),
        ("name", "   "),
        ("name", "Soft\nware"),
        ("name", "x" * 121),
        ("group_name", "Bus\niness"),
        ("kind", "asset"),
        ("archived", "false"),
        ("sort", "1"),
        ("note", "x" * 501),
    ])
    def test_a_bad_field_is_refused_naming_it(self, field, value):
        with pytest.raises(ValueError) as exc:
            cats.validate_category_fields({**VALID_CATEGORY, field: value})
        assert exc.value.field == field

    def test_a_bad_account_is_an_invalid_account_error_that_does_not_echo_it(self):
        with pytest.raises(InvalidAccountError) as exc:
            cats.validate_category_fields({**VALID_CATEGORY, "account": "not an account"})
        assert exc.value.field == "account"
        assert "not an account" not in str(exc.value)

    def test_a_bad_ledger_account_names_its_ledger(self):
        with pytest.raises(InvalidAccountError) as exc:
            cats.validate_category_fields({
                **VALID_CATEGORY, "ledger_accounts": {"business": "nope"},
            })
        assert exc.value.field == "ledger_accounts.business"

    def test_unknown_and_missing_fields_are_refused(self):
        with pytest.raises(ValueError, match="unknown category field"):
            cats.validate_category_fields({**VALID_CATEGORY, "colour": "red"})
        with pytest.raises(ValueError, match="missing category field"):
            cats.validate_category_fields({"name": "Software"})

    def test_origin_is_not_a_callers_to_set(self):
        with pytest.raises(ValueError, match="unknown category field"):
            cats.validate_category_fields({**VALID_CATEGORY, "origin": "seed"})


class TestValidateTagFields:
    def test_a_name_is_lowercased(self):
        assert cats.validate_tag_fields({"name": "Business"})["name"] == "business"

    def test_defaults(self):
        clean = cats.validate_tag_fields({"name": "travel/2026"})
        assert clean == {
            "name": "travel/2026", "color": "neutral", "description": "",
            "archived": False,
        }

    @pytest.mark.parametrize("name", ["two words", "", "-lead", "x" * 65, "a#b"])
    def test_a_name_beancount_cannot_take_is_refused(self, name):
        with pytest.raises(ValueError) as exc:
            cats.validate_tag_fields({"name": name})
        assert exc.value.field == "name"

    def test_the_space_refusal_says_what_is_allowed(self):
        with pytest.raises(ValueError, match="letters, digits and - _ / . only"):
            cats.validate_tag_fields({"name": "two words"})

    @pytest.mark.parametrize("field,value", [
        ("color", "#ff0000"),
        ("description", "x" * 501),
        ("archived", 2),
    ])
    def test_a_bad_field_is_refused_naming_it(self, field, value):
        with pytest.raises(ValueError) as exc:
            cats.validate_tag_fields({"name": "business", field: value})
        assert exc.value.field == field

    def test_every_badge_tone_is_a_color(self):
        for tone in cats.TAG_COLORS:
            assert cats.validate_tag_fields({"name": "x", "color": tone})["color"] == tone
