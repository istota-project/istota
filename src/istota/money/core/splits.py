"""Transaction splits: a classification's parts, and the cents each one takes.

A split is two to `MAX_SPLIT_PARTS` parts, each a percentage of the whole
transaction or a fixed amount, plus exactly one `rest` part that takes what is
left. A part may name its own category, add tags to the row's, and keep itself
out of named ledgers; a part that sets none of those inherits the row's
classification. An empty split (`()`, stored as `[]`) is an unsplit row.

Stored and sent as JSON objects: `{"percent": "50"}`, `{"amount": "40.00"}` or
`{"rest": true}`, each with optional `category_id`, `tags` and `skip_ledgers`.
Values are strings with at most two decimal places, written positive; the
transaction's sign applies to every part.

`resolve` fixes the cents by one rule: percentages of the whole are rounded
toward zero, so together they can never pass the total, and the `rest` part
takes every odd cent. A re-run on the same amount gives the same cents.

Pure: no database, no ledger. Validation errors carry `field` (via
`with_field`) with paths like `splits[1].percent`, and no message echoes a
submitted value.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Container, Sequence

from .categories import AMOUNT_RE, validate_ledger_name, validate_tag_name, with_field

logger = logging.getLogger(__name__)

MAX_SPLIT_PARTS = 10
# Bounds a part's `tags` and `skip_ledgers` lists, as `MAX_TAGS_PER_ACTION`
# bounds a rule's tags action.
MAX_PART_LIST_ITEMS = 20

SHARE_KINDS = ("percent", "amount", "rest")
_OPTIONAL_KEYS = ("category_id", "tags", "skip_ledgers")
_PART_KEYS = frozenset(SHARE_KINDS + _OPTIONAL_KEYS)
_HUNDRED = Decimal(100)


@dataclass(frozen=True)
class SplitPart:
    kind: str  # "percent" | "amount" | "rest"
    value: Decimal | None  # percent 0.01..100, or amount > 0; None for rest
    category_id: int | None = None
    tags: tuple[str, ...] = ()  # added to the row's tags for this part
    skip_ledgers: tuple[str, ...] = ()  # lowercased


@dataclass(frozen=True)
class ResolvedPart:
    """A part against one amount: `cents` carries the transaction's sign."""

    cents: int
    category_id: int | None
    tags: tuple[str, ...]
    skip_ledgers: tuple[str, ...]


class SplitUnfit(ValueError):
    """The fixed parts take more than the transaction holds.

    `field` names the first `amount` part, for the form; the message quotes
    no amount.
    """

    def __init__(self, total_cents: int, fixed_cents: int, field: str = "splits"):
        super().__init__("the fixed amounts add up to more than the transaction")
        self.total_cents = total_cents
        self.fixed_cents = fixed_cents
        self.field = field


# -----------------------------------------------------------------------------
# Static validation
# -----------------------------------------------------------------------------


def _share(value: Any, kind: str, path: str) -> Decimal:
    if not isinstance(value, str) or not AMOUNT_RE.fullmatch(value):
        raise with_field(
            ValueError(f"a {kind} is a number with at most two decimal places, like 12.50"),
            path,
        )
    share = Decimal(value)
    if share <= 0:
        raise with_field(ValueError(f"a {kind} must be greater than zero"), path)
    if kind == "percent" and share > _HUNDRED:
        raise with_field(ValueError("a percent is at most 100"), path)
    return share


def _name_list(value: Any, path: str, noun: str) -> list:
    if not isinstance(value, list):
        raise with_field(ValueError(f"{noun} must be a list of names"), path)
    if len(value) > MAX_PART_LIST_ITEMS:
        raise with_field(
            ValueError(f"a part takes at most {MAX_PART_LIST_ITEMS} {noun}"), path,
        )
    return value


def _normalize_part(
    raw: Any,
    path: str,
    category_ids: Container[int] | None,
    known_tags: Container[str] | None,
) -> dict:
    if not isinstance(raw, dict):
        raise with_field(
            ValueError("a part must be an object with percent, amount or rest"), path,
        )
    unknown = sorted(str(key) for key in set(raw) - _PART_KEYS)
    if unknown:
        raise with_field(ValueError("unknown part key(s): " + ", ".join(unknown)), path)
    shares = [kind for kind in SHARE_KINDS if kind in raw]
    if len(shares) != 1:
        raise with_field(
            ValueError("a part takes exactly one of percent, amount or rest"), path,
        )
    kind = shares[0]

    out: dict[str, Any] = {}
    if kind == "rest":
        if raw["rest"] is not True:
            raise with_field(ValueError("rest must be true"), f"{path}.rest")
        out["rest"] = True
    else:
        _share(raw[kind], kind, f"{path}.{kind}")
        out[kind] = raw[kind]

    if "category_id" in raw:
        category_id = raw["category_id"]
        if isinstance(category_id, bool) or not isinstance(category_id, int):
            raise with_field(
                ValueError("category_id must be a category id"), f"{path}.category_id",
            )
        if category_ids is not None and category_id not in category_ids:
            raise with_field(
                ValueError("there is no category with that id"), f"{path}.category_id",
            )
        out["category_id"] = category_id

    if "tags" in raw:
        names = []
        for i, name in enumerate(_name_list(raw["tags"], f"{path}.tags", "tags")):
            tag = validate_tag_name(name, f"{path}.tags[{i}]")
            if known_tags is not None and tag not in known_tags:
                raise with_field(ValueError("there is no tag with that name"), f"{path}.tags[{i}]")
            names.append(tag)
        if names:
            out["tags"] = list(dict.fromkeys(names))

    if "skip_ledgers" in raw:
        items = _name_list(raw["skip_ledgers"], f"{path}.skip_ledgers", "ledgers")
        ledgers = {
            validate_ledger_name(name, f"{path}.skip_ledgers[{i}]")
            for i, name in enumerate(items)
        }
        if ledgers:
            out["skip_ledgers"] = sorted(ledgers)

    return out


def validate_parts(
    raw: Any,
    *,
    category_ids: Container[int] | None,
    known_tags: Container[str] | None = None,
    path: str = "splits",
) -> list[dict]:
    """Check a submitted split and return it in the stored JSON form.

    `category_ids=None` skips the category membership check (a load-time
    read, as `rules._normalize_action` does); `known_tags=None` skips the
    tag one. Empty `tags` and `skip_ledgers` lists are left out of the result,
    tags keep their order with repeats removed, and ledgers are sorted.
    """
    if not isinstance(raw, list) or len(raw) < 2:
        raise with_field(ValueError("a split needs at least two parts"), path)
    if len(raw) > MAX_SPLIT_PARTS:
        raise with_field(ValueError(f"a split takes at most {MAX_SPLIT_PARTS} parts"), path)

    out: list[dict] = []
    percent_total = Decimal(0)
    seen_rest = False
    seen_plain = False
    for i, item in enumerate(raw):
        part_path = f"{path}[{i}]"
        part = _normalize_part(item, part_path, category_ids, known_tags)
        if "rest" in part:
            if seen_rest:
                raise with_field(ValueError("a split takes exactly one rest part"), f"{part_path}.rest")
            seen_rest = True
        if "percent" in part:
            percent_total += Decimal(part["percent"])
            if percent_total > _HUNDRED:
                raise with_field(
                    ValueError("the percentages add up to more than 100"), f"{part_path}.percent",
                )
        if not any(key in part for key in _OPTIONAL_KEYS):
            # Two parts that change nothing would book the same way.
            if seen_plain:
                raise with_field(
                    ValueError("only one part may leave category, tags and ledgers unset"),
                    part_path,
                )
            seen_plain = True
        out.append(part)

    if not seen_rest:
        raise with_field(ValueError("a split needs one rest part"), path)
    return out


# -----------------------------------------------------------------------------
# The stored form
# -----------------------------------------------------------------------------


def _part_from_dict(item: dict) -> SplitPart:
    kind = next(kind for kind in SHARE_KINDS if kind in item)
    return SplitPart(
        kind=kind,
        value=None if kind == "rest" else Decimal(item[kind]),
        category_id=item.get("category_id"),
        tags=tuple(item.get("tags", ())),
        skip_ledgers=tuple(item.get("skip_ledgers", ())),
    )


def parts_from_raw(raw: Any) -> tuple[SplitPart, ...]:
    """Parts from their JSON form (a stored row's, or a rule action's), `()`
    for `[]`. Raises `ValueError` on a shape `validate_parts` refuses."""
    if raw == []:
        return ()
    return tuple(_part_from_dict(item) for item in validate_parts(raw, category_ids=None))


def parts_from_json(text: str | None, *, txn_id: int | None = None) -> tuple[SplitPart, ...]:
    """A stored split, or `()` for an unsplit row.

    Lenient, as `rules.compile_rule_v2` is with shapes it cannot read: a value
    the static checks refuse (only a hand edit to the database writes one)
    loads as unsplit and logs the row id, never the value, so a bad row books
    whole rather than failing the pass.
    """
    if not text:
        return ()
    try:
        return parts_from_raw(json.loads(text))
    except ValueError:
        logger.warning("money_split_unreadable txn=%s", txn_id)
        return ()


def _value_text(value: Decimal) -> str:
    # Keeps what `validate_parts` accepts: no exponent, at most two places.
    return format(value, "f")


def parts_to_json(parts: Sequence[SplitPart]) -> str:
    """The stored form of `parts`; `"[]"` for an unsplit row."""
    out = []
    for part in parts:
        item: dict[str, Any] = (
            {"rest": True} if part.kind == "rest" else {part.kind: _value_text(part.value)}
        )
        if part.category_id is not None:
            item["category_id"] = part.category_id
        if part.tags:
            item["tags"] = list(part.tags)
        if part.skip_ledgers:
            item["skip_ledgers"] = list(part.skip_ledgers)
        out.append(item)
    return json.dumps(out)


# -----------------------------------------------------------------------------
# Cents
# -----------------------------------------------------------------------------


def _to_cents(value: Decimal) -> int:
    return int((value * 100).to_integral_value(rounding=ROUND_HALF_UP))


def resolve(
    parts: Sequence[SplitPart], amount: Decimal, *, keep_zero: bool = False,
) -> list[ResolvedPart]:
    """Each part's cents of `amount`, in order, with zero-cent parts dropped
    unless `keep_zero`.

    An unsplit row, or a row of amount 0, is the whole as one part that sets
    nothing. Raises `SplitUnfit` when the parts before `rest` take more than
    the whole.
    """
    total = abs(_to_cents(Decimal(amount)))
    if not parts or total == 0:
        return [ResolvedPart(cents=_to_cents(Decimal(amount)), category_id=None, tags=(), skip_ledgers=())]

    shares: list[int | None] = []
    taken = 0
    first_fixed: int | None = None
    for i, part in enumerate(parts):
        if part.kind == "amount":
            cents = _to_cents(part.value)
            if first_fixed is None:
                first_fixed = i
        elif part.kind == "percent":
            hundredths = _to_cents(part.value)
            cents = total * hundredths // 10000
        else:
            shares.append(None)
            continue
        shares.append(cents)
        taken += cents

    rest = total - taken
    if rest < 0:
        field = f"splits[{first_fixed}].amount" if first_fixed is not None else "splits"
        raise SplitUnfit(total, taken, field)

    sign = -1 if amount < 0 else 1
    resolved = []
    for part, cents in zip(parts, shares):
        part_cents = rest if cents is None else cents
        if part_cents == 0 and not keep_zero:
            continue
        resolved.append(
            ResolvedPart(
                cents=sign * part_cents,
                category_id=part.category_id,
                tags=part.tags,
                skip_ledgers=part.skip_ledgers,
            )
        )
    return resolved
