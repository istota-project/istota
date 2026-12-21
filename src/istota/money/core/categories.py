"""Transaction categories and tags: plain data and pure helpers, no DB access.

A category is a ledger-neutral classification: a name, an optional group above
it, a kind (expense, income or transfer) and the beancount account it books to
in any ledger without an override of its own. A rule classifies a transaction
into a category; which account that becomes is decided per ledger, by
:func:`account_for`. A tag is a label written onto the booked entry as
``#name``, so its name has to be one beancount accepts.

Every validation error carries a ``field`` attribute naming the part of the
submitted body at fault (``"account"``, ``"ledger_accounts.business"``), which
the routes return beside the message so the form can show it next to that
field. Messages never echo the submitted value.

The account check is `config_store._is_account`, reached through a
function-scope import as `core/rules.py` reaches it, so this module stays a
leaf at import time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field as dataclass_field
from typing import Any

KINDS = ("expense", "income", "transfer")
ORIGINS = ("seed", "user")
# The `Badge` variants of @minot/ui. A tag's colour is one of these and never
# free CSS, so the page renders it with the design system's own tones.
TAG_COLORS = ("neutral", "danger", "warn", "success", "info", "partial")
TAG_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9\-_/.]{0,63}$")
# A positive amount or percentage as rules and splits store it. ASCII digits
# only: `\d` would admit any Unicode digit, which `Decimal` reads.
AMOUNT_RE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,2})?")

# A deeper account keeps every segment below the group in the name, joined
# with the same mark the label puts between group and name, so
# `Expenses:A:B:C` reads `A › B › C` and never collides with `Expenses:A:X:C`.
LABEL_SEPARATOR = " › "

MAX_NAME_CHARS = 120
MAX_NOTE_CHARS = 500
MAX_LEDGER_CHARS = 120
MAX_TAG_DESCRIPTION_CHARS = 500

_ROOT_KINDS = {"Expenses": "expense", "Income": "income"}
_KIND_ROOTS = {"expense": "Expenses", "income": "Income"}

CATEGORY_FIELDS = (
    "name", "group_name", "kind", "account", "archived", "sort", "note",
    "ledger_accounts",
)
_CATEGORY_REQUIRED = ("name", "kind", "account")
_CATEGORY_DEFAULTS: dict[str, Any] = {
    "group_name": "",
    "archived": False,
    "sort": 0,
    "note": "",
    "ledger_accounts": {},
}

TAG_FIELDS = ("name", "color", "description", "archived")
_TAG_DEFAULTS: dict[str, Any] = {
    "color": "neutral",
    "description": "",
    "archived": False,
}


@dataclass(frozen=True)
class Category:
    id: int
    name: str
    group_name: str
    kind: str
    account: str
    archived: bool
    origin: str
    # lowercased ledger name -> account
    ledger_accounts: dict[str, str] = dataclass_field(default_factory=dict)


def with_field(exc: ValueError, field: str) -> ValueError:
    """Attach the body path a validation error is about, and return it."""
    exc.field = field  # type: ignore[attr-defined]
    return exc


def category_label(c: Category) -> str:
    if c.group_name:
        return f"{c.group_name}{LABEL_SEPARATOR}{c.name}"
    return c.name


def account_for(c: Category, ledger: str) -> str:
    return c.ledger_accounts.get(ledger.lower(), c.account)


def _is_account(value: str) -> bool:
    from istota.money.config_store import _is_account as is_account

    return isinstance(value, str) and is_account(value)


def derive_from_account(account: str) -> tuple[str, str, str]:
    """``(group, name, kind)`` for a category that books to ``account``.

    The second segment is the group when there are three or more, and the rest
    is the name. The kind comes from the root: ``Expenses`` and ``Income`` are
    themselves, anything else (``Equity:Transfers``, ``Liabilities:CreditCard``)
    is a transfer.
    """
    if not _is_account(account):
        raise ValueError("expected a beancount account like Expenses:Food:Groceries")
    parts = account.split(":")
    kind = _ROOT_KINDS.get(parts[0], "transfer")
    if len(parts) == 2:
        return "", parts[1], kind
    return parts[1], LABEL_SEPARATOR.join(parts[2:]), kind


def suggest_account(kind: str, group: str, name: str) -> str | None:
    """The editable account suggestion for a new category, or None for a transfer.

    Each component goes through `transactions.account_component`, and a name
    holding the label separator splits back into its segments, so a category
    derived from an account suggests that same account.
    """
    from .transactions import account_component

    root = _KIND_ROOTS.get(kind)
    if root is None:
        return None
    components = [root]
    if group.strip():
        components.append(account_component(group))
    for segment in name.split(LABEL_SEPARATOR.strip()):
        if segment.strip():
            components.append(account_component(segment.strip()))
    if len(components) == 1:
        return None
    return ":".join(components)


def _single_line(value: Any, field: str, *, required: bool, limit: int) -> str:
    if not isinstance(value, str):
        raise with_field(ValueError(f"{field} must be text"), field)
    value = value.strip()
    if required and not value:
        raise with_field(ValueError(f"{field} must not be empty"), field)
    if "\n" in value or "\r" in value:
        raise with_field(ValueError(f"{field} must be one line"), field)
    if len(value) > limit:
        raise with_field(
            ValueError(f"{field} is longer than {limit} characters"), field,
        )
    return value


def _strict_bool(value: Any, field: str) -> bool:
    # Never `bool(value)`: `bool("false")` is True.
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise with_field(ValueError(f"{field} must be a boolean"), field)


def _account(value: Any, field: str, example: str) -> str:
    from istota.money.config_store import InvalidAccountError

    if not _is_account(value):
        raise with_field(
            InvalidAccountError(f"{field} must be a beancount account like {example}"),
            field,
        )
    return value


def validate_ledger_name(ledger: Any, field: str = "ledger") -> str:
    """A ledger key as stored: trimmed, lowercased, non-empty."""
    return _single_line(ledger, field, required=True, limit=MAX_LEDGER_CHARS).lower()


def validate_ledger_account(account: Any, field: str) -> str:
    return _account(account, field, "Expenses:Business:Software")


def parse_ledger_account_flags(pairs: list[str]) -> dict[str, str]:
    """Repeated ``--ledger-account LEDGER=ACCOUNT`` flags as a map, keys lowercased.

    Shared by `istota money categories` and the skill's `categories`. The
    store validates the accounts; a refusal here names the flag by position.
    """
    out: dict[str, str] = {}
    for index, pair in enumerate(pairs, start=1):
        ledger, separator, account = pair.partition("=")
        if not separator:
            raise ValueError(f"--ledger-account {index}: expected LEDGER=ACCOUNT")
        out[ledger.strip().lower()] = account.strip()
    return out


def changed_ledger_accounts(
    current: dict[str, str], set_pairs: list[str], clear: list[str],
) -> dict[str, str]:
    """A category's ledger map after ``--ledger-account`` and
    ``--clear-ledger-account``: the stored map with those set and cleared."""
    ledgers = dict(current)
    ledgers.update(parse_ledger_account_flags(set_pairs))
    for ledger in clear:
        ledgers.pop(ledger.strip().lower(), None)
    return ledgers


def validate_category_fields(fields: dict) -> dict:
    """Validate a complete category and return it normalized.

    Complete, not partial: an update merges the stored row with the change and
    validates the result. Names are trimmed, since unlike a rule's match value
    their surrounding spaces mean nothing. Ledger keys are lowercased.
    """
    unknown = sorted(set(fields) - set(CATEGORY_FIELDS))
    if unknown:
        raise ValueError("unknown category field(s): " + ", ".join(unknown))
    missing = [key for key in _CATEGORY_REQUIRED if key not in fields]
    if missing:
        raise ValueError("missing category field(s): " + ", ".join(missing))

    out: dict[str, Any] = {**_CATEGORY_DEFAULTS, **fields}
    out["name"] = _single_line(out["name"], "name", required=True, limit=MAX_NAME_CHARS)
    out["group_name"] = _single_line(
        out["group_name"], "group_name", required=False, limit=MAX_NAME_CHARS,
    )
    if out["kind"] not in KINDS:
        raise with_field(
            ValueError(f"kind must be one of {', '.join(KINDS)}"), "kind",
        )
    out["account"] = _account(out["account"], "account", "Expenses:Business:Software")
    out["archived"] = _strict_bool(out["archived"], "archived")

    sort = out["sort"]
    if isinstance(sort, bool) or not isinstance(sort, int):
        raise with_field(ValueError("sort must be an integer"), "sort")

    note = out["note"]
    if not isinstance(note, str):
        raise with_field(ValueError("note must be text"), "note")
    if len(note) > MAX_NOTE_CHARS:
        raise with_field(
            ValueError(f"note is longer than {MAX_NOTE_CHARS} characters"), "note",
        )

    raw_ledgers = out["ledger_accounts"]
    if not isinstance(raw_ledgers, dict):
        raise with_field(
            ValueError("ledger_accounts must map a ledger to an account"),
            "ledger_accounts",
        )
    ledgers: dict[str, str] = {}
    for ledger, account in raw_ledgers.items():
        key = validate_ledger_name(ledger, "ledger_accounts")
        ledgers[key] = validate_ledger_account(account, f"ledger_accounts.{key}")
    out["ledger_accounts"] = ledgers

    return {key: out[key] for key in CATEGORY_FIELDS}


def validate_tag_name(name: Any, field: str = "name") -> str:
    if not isinstance(name, str):
        raise with_field(ValueError("a tag name must be text"), field)
    lowered = name.strip().lower()
    if not lowered:
        raise with_field(ValueError("a tag name must not be empty"), field)
    if len(lowered) > 64:
        raise with_field(ValueError("a tag name is at most 64 characters"), field)
    if not TAG_NAME_RE.match(lowered):
        raise with_field(
            ValueError(
                "tags may contain letters, digits and - _ / . only, "
                "starting with a letter or digit",
            ),
            field,
        )
    return lowered


def validate_tag_fields(fields: dict) -> dict:
    """Validate a complete tag and return it normalized. The name is lowercased."""
    unknown = sorted(set(fields) - set(TAG_FIELDS))
    if unknown:
        raise ValueError("unknown tag field(s): " + ", ".join(unknown))
    if "name" not in fields:
        raise ValueError("missing tag field(s): name")

    out: dict[str, Any] = {**_TAG_DEFAULTS, **fields}
    out["name"] = validate_tag_name(out["name"])
    if out["color"] not in TAG_COLORS:
        raise with_field(
            ValueError(f"color must be one of {', '.join(TAG_COLORS)}"), "color",
        )
    description = out["description"]
    if not isinstance(description, str):
        raise with_field(ValueError("description must be text"), "description")
    if len(description) > MAX_TAG_DESCRIPTION_CHARS:
        raise with_field(
            ValueError(
                f"description is longer than {MAX_TAG_DESCRIPTION_CHARS} characters",
            ),
            "description",
        )
    out["archived"] = _strict_bool(out["archived"], "archived")
    return {key: out[key] for key in TAG_FIELDS}
