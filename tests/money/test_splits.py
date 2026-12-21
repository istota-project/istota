"""The split core: part validation, the stored form and the cents rule."""

from __future__ import annotations

import json
import logging
from decimal import Decimal

import pytest

from istota.money.core.splits import (
    MAX_SPLIT_PARTS,
    ResolvedPart,
    SplitPart,
    SplitUnfit,
    parts_from_json,
    parts_to_json,
    resolve,
    validate_parts,
)

CATEGORIES = {12, 31, 44}


def _field_of(raw, **kwargs) -> str:
    with pytest.raises(ValueError) as info:
        validate_parts(raw, category_ids=kwargs.pop("category_ids", CATEGORIES), **kwargs)
    return getattr(info.value, "field", None)


def _parts(raw) -> tuple[SplitPart, ...]:
    return parts_from_json(json.dumps(validate_parts(raw, category_ids=CATEGORIES)))


def _cents(parts, amount: str) -> list[int]:
    return [part.cents for part in resolve(parts, Decimal(amount))]


# -----------------------------------------------------------------------------
# validate_parts
# -----------------------------------------------------------------------------


class TestValidateParts:
    def test_the_business_share_normalizes(self):
        out = validate_parts(
            [{"percent": "50", "tags": ["Business"]}, {"rest": True}],
            category_ids=CATEGORIES,
        )
        assert out == [{"percent": "50", "tags": ["business"]}, {"rest": True}]

    def test_a_receipt_with_categories_and_skips(self):
        out = validate_parts(
            [
                {"amount": "62.40", "category_id": 12},
                {"amount": "18.99", "category_id": 31, "skip_ledgers": ["Cynium", "cynium"]},
                {"rest": True, "category_id": 44},
            ],
            category_ids=CATEGORIES,
        )
        assert out == [
            {"amount": "62.40", "category_id": 12},
            {"amount": "18.99", "category_id": 31, "skip_ledgers": ["cynium"]},
            {"rest": True, "category_id": 44},
        ]

    def test_empty_lists_are_left_out_of_the_stored_form(self):
        out = validate_parts(
            [{"percent": "10", "category_id": 12, "tags": [], "skip_ledgers": []}, {"rest": True}],
            category_ids=CATEGORIES,
        )
        assert out == [{"percent": "10", "category_id": 12}, {"rest": True}]

    @pytest.mark.parametrize("raw", [None, {}, "50%", [{"rest": True}]])
    def test_fewer_than_two_parts_or_not_a_list(self, raw):
        assert _field_of(raw) == "splits"

    def test_more_than_the_maximum(self):
        raw = [{"amount": "1", "category_id": 12, "tags": [f"t{i}"]} for i in range(MAX_SPLIT_PARTS)]
        raw.append({"rest": True})
        assert _field_of(raw) == "splits"

    def test_no_rest_part(self):
        assert _field_of([{"percent": "50"}, {"percent": "50", "tags": ["b"]}]) == "splits"

    def test_a_second_rest_part(self):
        assert _field_of([{"rest": True}, {"rest": True, "tags": ["b"]}]) == "splits[1].rest"

    def test_rest_must_be_true(self):
        assert _field_of([{"percent": "50", "tags": ["b"]}, {"rest": False}]) == "splits[1].rest"

    def test_two_shares_in_one_part(self):
        assert _field_of([{"percent": "50", "amount": "1", "tags": ["b"]}, {"rest": True}]) == "splits[0]"

    def test_no_share_in_a_part(self):
        assert _field_of([{"tags": ["b"]}, {"rest": True}]) == "splits[0]"

    def test_an_unknown_key(self):
        assert _field_of([{"percent": "50", "memo": "x"}, {"rest": True}]) == "splits[0]"

    def test_a_part_must_be_an_object(self):
        assert _field_of(["50%", {"rest": True}]) == "splits[0]"

    @pytest.mark.parametrize("value", ["0", "0.00", "100.01", "150", "-5", "5.555", "٥٠", 50, "", " 50"])
    def test_percent_bounds_and_form(self, value):
        assert _field_of([{"percent": value, "tags": ["b"]}, {"rest": True}]) == "splits[0].percent"

    def test_one_hundred_percent_is_allowed(self):
        assert validate_parts([{"percent": "100", "tags": ["b"]}, {"rest": True}], category_ids=CATEGORIES)

    @pytest.mark.parametrize("value", ["0", "0.00", "-1", "1.234", "1e3", 12])
    def test_amount_form(self, value):
        assert _field_of([{"amount": value, "tags": ["b"]}, {"rest": True}]) == "splits[0].amount"

    def test_percentages_together_at_most_one_hundred(self):
        raw = [{"percent": "60", "tags": ["a"]}, {"percent": "40.01", "tags": ["b"]}, {"rest": True}]
        assert _field_of(raw) == "splits[1].percent"

    def test_two_parts_that_set_nothing(self):
        assert _field_of([{"percent": "50"}, {"rest": True}]) == "splits[1]"

    def test_one_part_that_sets_nothing_is_fine(self):
        assert validate_parts([{"percent": "50", "tags": ["b"]}, {"rest": True}], category_ids=CATEGORIES)

    def test_an_unknown_category(self):
        assert _field_of([{"percent": "50", "category_id": 99}, {"rest": True}]) == "splits[0].category_id"

    @pytest.mark.parametrize("value", [True, "12", 1.0, None])
    def test_category_id_must_be_an_int(self, value):
        assert _field_of([{"percent": "50", "category_id": value}, {"rest": True}]) == "splits[0].category_id"

    def test_category_membership_is_skipped_without_ids(self):
        out = validate_parts([{"percent": "50", "category_id": 99}, {"rest": True}], category_ids=None)
        assert out[0]["category_id"] == 99

    def test_a_bad_tag_names_its_index(self):
        assert _field_of([{"percent": "50", "tags": ["ok", "#bad"]}, {"rest": True}]) == "splits[0].tags[1]"

    def test_tags_must_be_a_list(self):
        assert _field_of([{"percent": "50", "tags": "business"}, {"rest": True}]) == "splits[0].tags"

    def test_an_unknown_tag_when_tags_are_known(self):
        raw = [{"percent": "50", "tags": ["business"]}, {"rest": True}]
        assert _field_of(raw, known_tags={"other"}) == "splits[0].tags[0]"
        assert validate_parts(raw, category_ids=CATEGORIES, known_tags={"business"})

    def test_a_bad_ledger_names_its_index(self):
        assert _field_of([{"percent": "50", "skip_ledgers": ["ok", ""]}, {"rest": True}]) == "splits[0].skip_ledgers[1]"

    def test_the_path_prefix_is_the_callers(self):
        assert _field_of([{"percent": "0", "tags": ["b"]}, {"rest": True}], path="actions[2].parts") == "actions[2].parts[0].percent"

    def test_no_message_echoes_a_value(self):
        with pytest.raises(ValueError) as info:
            validate_parts([{"percent": "731.5", "tags": ["b"]}, {"rest": True}], category_ids=CATEGORIES)
        assert "731" not in str(info.value)
        with pytest.raises(ValueError) as info:
            validate_parts([{"percent": "5", "tags": ["secretname"]}, {"rest": True}], category_ids=CATEGORIES, known_tags=set())
        assert "secretname" not in str(info.value)


# -----------------------------------------------------------------------------
# The stored form
# -----------------------------------------------------------------------------


class TestStoredForm:
    def test_round_trip(self):
        raw = [
            {"percent": "33.33", "category_id": 12, "tags": ["a", "b"], "skip_ledgers": ["cynium"]},
            {"amount": "4.50", "category_id": 31},
            {"rest": True},
        ]
        parts = _parts(raw)
        assert parts == (
            SplitPart("percent", Decimal("33.33"), 12, ("a", "b"), ("cynium",)),
            SplitPart("amount", Decimal("4.50"), 31),
            SplitPart("rest", None),
        )
        assert json.loads(parts_to_json(parts)) == raw
        assert parts_from_json(parts_to_json(parts)) == parts

    def test_unsplit_is_empty(self):
        assert parts_from_json("[]") == ()
        assert parts_from_json(None) == ()
        assert parts_from_json("") == ()
        assert parts_to_json(()) == "[]"

    @pytest.mark.parametrize(
        "text",
        ["not json", "{}", '[{"rest": true}]', '[{"percent": "500"}, {"rest": true}]', "[1, 2]"],
    )
    def test_an_unreadable_value_loads_as_unsplit_and_logs_no_values(self, text, caplog):
        with caplog.at_level(logging.WARNING, logger="istota.money.core.splits"):
            assert parts_from_json(text, txn_id=7) == ()
        assert "money_split_unreadable txn=7" in caplog.text
        assert "500" not in caplog.text


# -----------------------------------------------------------------------------
# resolve
# -----------------------------------------------------------------------------


class TestResolve:
    def test_half_of_a_phone_bill(self):
        parts = _parts([{"percent": "50", "tags": ["business"]}, {"rest": True}])
        resolved = resolve(parts, Decimal("-80.00"))
        assert resolved == [
            ResolvedPart(cents=-4000, category_id=None, tags=("business",), skip_ledgers=()),
            ResolvedPart(cents=-4000, category_id=None, tags=(), skip_ledgers=()),
        ]

    def test_the_rest_takes_the_odd_cent(self):
        parts = _parts([{"percent": "33.33", "tags": ["a"]}, {"percent": "33.33", "tags": ["b"]}, {"rest": True}])
        assert _cents(parts, "-10.00") == [-333, -333, -334]

    def test_a_share_rounds_toward_zero(self):
        parts = _parts([{"percent": "50", "tags": ["a"]}, {"rest": True}])
        assert _cents(parts, "-0.03") == [-1, -2]
        assert _cents(parts, "0.03") == [1, 2]

    def test_a_zero_cent_part_is_dropped(self):
        parts = _parts([{"percent": "50", "tags": ["business"]}, {"rest": True}])
        resolved = resolve(parts, Decimal("-0.01"))
        assert [(p.cents, p.tags) for p in resolved] == [(-1, ())]

    def test_a_zero_rest_is_dropped(self):
        parts = _parts([{"percent": "60", "tags": ["a"]}, {"percent": "40", "tags": ["b"]}, {"rest": True}])
        assert [(p.cents, p.tags) for p in resolve(parts, Decimal("-10.00"))] == [(-600, ("a",)), (-400, ("b",))]

    def test_fixed_amounts(self):
        parts = _parts([
            {"amount": "62.40", "category_id": 12},
            {"amount": "18.99", "category_id": 31},
            {"rest": True, "category_id": 44},
        ])
        resolved = resolve(parts, Decimal("-120.00"))
        assert [(p.cents, p.category_id) for p in resolved] == [(-6240, 12), (-1899, 31), (-3861, 44)]

    def test_percent_is_of_the_whole_beside_fixed_amounts(self):
        parts = _parts([{"amount": "20.00", "category_id": 12}, {"percent": "50", "tags": ["b"]}, {"rest": True}])
        assert _cents(parts, "-100.00") == [-2000, -5000, -3000]

    def test_fixed_amounts_over_the_total(self):
        parts = _parts([{"amount": "40.00", "tags": ["b"]}, {"rest": True}])
        with pytest.raises(SplitUnfit) as info:
            resolve(parts, Decimal("-35.00"))
        assert info.value.total_cents == 3500
        assert info.value.fixed_cents == 4000
        assert info.value.field == "splits[0].amount"
        assert "35" not in str(info.value) and "40" not in str(info.value)
        assert isinstance(info.value, ValueError)

    def test_the_unfit_field_names_the_first_fixed_part(self):
        parts = _parts([{"percent": "50", "tags": ["a"]}, {"amount": "60.00", "tags": ["b"]}, {"rest": True}])
        with pytest.raises(SplitUnfit) as info:
            resolve(parts, Decimal("100.00"))
        assert info.value.field == "splits[1].amount"
        assert info.value.fixed_cents == 11000

    def test_a_refund_keeps_its_sign(self):
        parts = _parts([{"percent": "25", "tags": ["business"]}, {"rest": True}])
        assert _cents(parts, "80.00") == [2000, 6000]

    def test_amount_zero_is_not_split(self):
        parts = _parts([{"percent": "50", "tags": ["business"]}, {"rest": True}])
        assert resolve(parts, Decimal("0")) == [ResolvedPart(cents=0, category_id=None, tags=(), skip_ledgers=())]
        assert resolve(parts, Decimal("0.00")) == [ResolvedPart(cents=0, category_id=None, tags=(), skip_ledgers=())]

    def test_unsplit_is_the_whole_as_one_part(self):
        assert resolve((), Decimal("-80.00")) == [ResolvedPart(cents=-8000, category_id=None, tags=(), skip_ledgers=())]

    def test_parts_always_sum_to_the_total_and_repeat(self):
        part_sets = [
            _parts([{"percent": "50", "tags": ["a"]}, {"rest": True}]),
            _parts([{"percent": "33.33", "tags": ["a"]}, {"percent": "33.33", "tags": ["b"]}, {"rest": True}]),
            _parts([{"percent": "12.5", "tags": ["a"]}, {"percent": "0.01", "tags": ["b"]}, {"percent": "87.49", "tags": ["c"]}, {"rest": True}]),
            _parts([{"amount": "0.05", "tags": ["a"]}, {"percent": "50", "tags": ["b"]}, {"rest": True}]),
            _parts([{"percent": "100", "tags": ["a"]}, {"rest": True}]),
        ]
        for parts in part_sets:
            for step in range(300):
                cents = step * 37 + 107
                for sign in (-1, 1):
                    amount = Decimal(sign * cents) / 100
                    first = resolve(parts, amount)
                    assert sum(p.cents for p in first) == sign * cents
                    assert all(p.cents != 0 and (p.cents > 0) == (sign > 0) for p in first)
                    assert resolve(parts, amount) == first
