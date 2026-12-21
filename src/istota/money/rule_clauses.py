"""Writing a transaction rule from a command line: the `--when` / `--then` grammar.

One parser for `istota money rules add|update` and the skill's
`transaction-rules set`, so the operator and the model write rules the same
way and get the same refusals.

    --when FIELD:OP:VALUE        description:contains:GITHUB, amount:gt:20,
                                 amount:between:10..50, direction:is:debit
    --then skip[:LEDGER]
    --then rename:PAYEE
    --then category:LABEL        Business › Software, or Software alone when
                                 one category has that name; > stands for ›
    --then notes:TEXT
    --then tags:NAME[,NAME...]
    --then book:[LEDGER:]posting|contra:ACCOUNT
    --then split:PART|PART...    50%;tags=business|rest

A split part, for `--then split:` and the skill's `classify --split`:

    SHARE(;KEY=VALUE)*           50%;tags=business, 40.00;category=Food › Groceries,
                                 rest; KEY is category (a label or an id),
                                 tags or skip (comma-separated names)

A clause is split at its first colons only, so a value keeps colons of its
own. Each clause becomes one condition or one action, in order, which is what
lets a refusal `rules.validate_rule_v2` reports at `conditions[1].op` read as
`--when 2` to someone who typed clauses. No message carries a clause's value:
it is the user's financial data, and it reaches an Ansible log or a model's
context.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

from istota.money import config_store
from istota.money.core.categories import Category, category_label, with_field
from istota.money.core.rules import BOOK_SLOTS, DEFAULT_PRIORITY, MAX_PRIORITY, MIN_PRIORITY

# The rule keys a command line writes. `origin` is not one: a rule written
# here is a user rule, and an update keeps the stored origin.
_WRITE_KEYS = (
    "name", "source", "priority", "enabled", "note", "hint", "conditions", "actions",
)

_CLAUSE_PATH = re.compile(r"^(conditions|actions|splits)\[(\d+)\](?:\.parts\[(\d+)\])?")
_CLAUSE_FLAGS = {"conditions": "--when", "actions": "--then", "splits": "--split"}

# A split part's KEY=VALUE items, as the part keys `splits.validate_parts` reads.
_SPLIT_KEYS = {"category": "category_id", "tags": "tags", "skip": "skip_ledgers"}
_CATEGORY_ID = re.compile(r"[0-9]+")


def parse_when(text: str, index: int) -> dict:
    """One `--when` clause as a condition. The engine validates the rest."""
    path = f"conditions[{index}]"
    parts = text.split(":", 2)
    if len(parts) != 3:
        raise with_field(ValueError("expected FIELD:OP:VALUE"), path)
    field_name, op, value = parts[0].strip(), parts[1].strip(), parts[2]
    if field_name == "amount":
        if op == "between":
            low, separator, high = value.partition("..")
            if not separator:
                raise with_field(ValueError("between takes MIN..MAX"), f"{path}.value")
            return {
                "field": field_name, "op": op,
                "value": {"min": low.strip(), "max": high.strip()},
            }
        value = value.strip()
    elif field_name == "direction":
        value = value.strip()
    return {"field": field_name, "op": op, "value": value}


def _parse_book(rest: str, path: str) -> dict:
    # An account starts with an uppercase letter, so a slot name in the second
    # place can only mean the first token is a ledger.
    tokens = rest.split(":")
    if len(tokens) >= 3 and tokens[1].strip() in BOOK_SLOTS:
        ledger, slot, account = tokens[0], tokens[1], ":".join(tokens[2:])
    elif len(tokens) >= 2 and tokens[0].strip() in BOOK_SLOTS:
        ledger, slot, account = "", tokens[0], ":".join(tokens[1:])
    else:
        raise with_field(
            ValueError("book takes [LEDGER:]posting|contra:ACCOUNT"), path,
        )
    return {
        "type": "book", "ledger": ledger.strip(), "slot": slot.strip(),
        "account": account.strip(),
    }


def parse_then(text: str, index: int, categories: Iterable[Category]) -> dict:
    """One `--then` clause as an action, a category label resolved to its id."""
    path = f"actions[{index}]"
    kind, _, rest = text.partition(":")
    kind = kind.strip()
    if kind == "skip":
        return {"type": "skip", "ledger": rest.strip()}
    if kind == "rename":
        return {"type": "rename", "payee": rest}
    if kind == "notes":
        return {"type": "notes", "notes": rest}
    if kind == "tags":
        return {"type": "tags", "add": [name.strip() for name in rest.split(",")]}
    if kind == "category":
        return {
            "type": "category",
            "category_id": resolve_category(rest, categories, path=f"{path}.category_id"),
        }
    if kind == "book":
        return _parse_book(rest, path)
    if kind == "split":
        return {
            "type": "split",
            "parts": [
                parse_split_part(part, i, categories, prefix=f"{path}.parts")
                for i, part in enumerate(rest.split("|"))
            ],
        }
    raise with_field(
        ValueError("expected skip, rename, category, notes, tags, book or split"),
        f"{path}.type",
    )


def parse_split_part(
    text: str, index: int, categories: Iterable[Category], *, prefix: str = "splits",
) -> dict:
    """One split part, `SHARE(;KEY=VALUE)*`, in the form `splits.validate_parts` reads.

    SHARE is `50%`, `40.00` or `rest`. `category` takes a label, as
    `resolve_category` reads one, or an id; `tags` and `skip` take
    comma-separated names. The share's number and the names are checked by
    `validate_parts`, at the same `{prefix}[index]` path, so this reads only
    the shape. `prefix` is `actions[n].parts` for a rule's split action.
    """
    path = f"{prefix}[{index}]"
    share, *items = text.split(";")
    share = share.strip()
    if not share:
        raise with_field(ValueError("a part starts with its share: 50%, 40.00 or rest"), path)
    part: dict[str, Any]
    if share.lower() == "rest":
        part = {"rest": True}
    elif share.endswith("%"):
        part = {"percent": share[:-1].strip()}
    else:
        part = {"amount": share}
    for item in items:
        key, separator, value = item.partition("=")
        key = key.strip().lower()
        if not separator or key not in _SPLIT_KEYS:
            raise with_field(
                ValueError("after the share, each ;-separated item is category=, tags= or skip="),
                path,
            )
        name = _SPLIT_KEYS[key]
        if name in part:
            raise with_field(ValueError(f"{key}= is given more than once"), path)
        if name == "category_id":
            value = value.strip()
            part[name] = (
                int(value) if _CATEGORY_ID.fullmatch(value)
                else resolve_category(value, categories, path=f"{path}.category_id")
            )
        else:
            part[name] = [entry.strip() for entry in value.split(",") if entry.strip()]
    return part


def _label_key(text: str) -> str:
    segments = text.replace(">", "›").split("›")
    return "›".join(segment.strip().lower() for segment in segments)


def resolve_category(
    label: str, categories: Iterable[Category], *, path: str = "category",
) -> int:
    """The id of the category `label` names: `Group › Name`, or a unique name.

    Case-insensitive, with `>` accepted for `›`. Archived categories count, as
    they do for a rule that already names one.
    """
    key = _label_key(label)
    if not key.replace("›", ""):
        raise with_field(
            ValueError("name a category by its label, like Business › Software"), path,
        )
    categories = list(categories)
    matches = [c for c in categories if _label_key(category_label(c)) == key]
    if not matches:
        matches = [c for c in categories if _label_key(c.name) == key]
    if not matches:
        raise with_field(
            ValueError("no category has that label; the categories list shows them"), path,
        )
    if len(matches) > 1:
        ids = ", ".join(str(c.id) for c in sorted(matches, key=lambda c: c.id))
        raise with_field(
            ValueError(
                f"that name fits {len(matches)} categories (ids {ids}); "
                "give it as Group › Name",
            ),
            path,
        )
    return matches[0].id


def clause_message(
    exc: ValueError, *, when: bool = True, then: bool = True, splits: bool = False,
) -> str:
    """The refusal, pointed at the clause it is about when clauses were given.

    A path into conditions or actions that came from the stored rule rather
    than from clauses is left as the engine wrote it. With `splits`, a
    `splits[n]` path reads as `--split n+1`, for `classify --split`. A path
    into a split action's parts names the part too: `--then 2, part 1`.
    """
    field = getattr(exc, "field", None)
    from_clauses = {"conditions": when, "actions": then, "splits": splits}
    if isinstance(field, str):
        match = _CLAUSE_PATH.match(field)
        if match and from_clauses[match.group(1)]:
            where = f"{_CLAUSE_FLAGS[match.group(1)]} {int(match.group(2)) + 1}"
            if match.group(3) is not None:
                where += f", part {int(match.group(3)) + 1}"
            return f"{where}: {exc}"
        if field in from_clauses and from_clauses[field]:
            return f"{_CLAUSE_FLAGS[field]}: {exc}"
    return str(exc)


def write_rule(
    db_path: Path | str,
    rule_id: int | None,
    *,
    when: Sequence[str],
    then: Sequence[str],
    changes: dict[str, Any],
) -> dict | None:
    """Create a rule (`rule_id` None) or change one, from clauses and flag values.

    On a change, `--when` clauses replace every condition and `--then` clauses
    every action; anything the command line does not name keeps its stored
    value, since the store's update replaces the whole rule. Returns None when
    `rule_id` names no rule. Raises `ValueError` with the message pointed at
    the clause (`clause_message`), or `config_store.RulesNotMigratedError`.
    """
    if not config_store.rules_v2_migrated(db_path):
        raise config_store.RulesNotMigratedError()
    fields = dict(changes)
    try:
        if when:
            fields["conditions"] = [parse_when(text, i) for i, text in enumerate(when)]
        if then:
            categories = list(config_store.load_categories(db_path).values())
            fields["actions"] = [
                parse_then(text, i, categories) for i, text in enumerate(then)
            ]
        if rule_id is None:
            return config_store.create_transaction_rule(db_path, **fields)
        stored = config_store.get_transaction_rule(db_path, rule_id)
        if stored is None:
            return None
        merged = {key: stored[key] for key in _WRITE_KEYS}
        merged.update(fields)
        return config_store.update_transaction_rule(db_path, rule_id, **merged)
    except config_store.RulesNotMigratedError:
        raise
    except ValueError as exc:
        raise ValueError(clause_message(exc, when=bool(when), then=bool(then))) from exc


def preview_rule(
    db_path: Path | str,
    *,
    source: str,
    when: Sequence[str],
    limit: int | None = None,
    offset: int = 0,
    since: str | None = None,
    ledgers: Sequence = (),
) -> dict:
    """`transactions.rule_preview` over `--when` clauses, for `rules preview`
    and the skill's `transaction-rules preview`, over every stored row in
    scope. A refusal names the clause by position, as `write_rule`'s do."""
    from datetime import date

    from istota.money.core.transactions import RULE_PREVIEW_EXAMPLES, rule_preview

    since_date = None
    if since:
        try:
            since_date = date.fromisoformat(since)
        except ValueError:
            raise ValueError("--since must be a date, YYYY-MM-DD") from None
    try:
        conditions = [parse_when(text, i) for i, text in enumerate(when)]
        return rule_preview(
            db_path, source=source, conditions=conditions,
            limit=RULE_PREVIEW_EXAMPLES if limit is None else limit,
            offset=offset, since=since_date, ledgers=ledgers,
        )
    except ValueError as exc:
        raise ValueError(clause_message(exc, then=False)) from exc


def add_preview_arguments(parser: argparse.ArgumentParser) -> None:
    """`--when` plus the paging flags `preview_rule` takes."""
    add_when_argument(parser)
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Matches listed per page, at most 500 (default 10)",
    )
    parser.add_argument(
        "--offset", type=int, default=0,
        help="Matches to skip, to page past the first",
    )
    parser.add_argument(
        "--since", metavar="YYYY-MM-DD",
        help="Only rows dated on or after this day (default: every stored row)",
    )


def add_when_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--when", action="append", default=[], metavar="FIELD:OP:VALUE",
        help="A condition, repeatable; all must match "
             "(description:contains:GITHUB, amount:between:10..50)",
    )


def add_clause_arguments(parser: argparse.ArgumentParser) -> None:
    """The rule-writing flags `rules add|update` and `transaction-rules set` share.

    No argparse defaults on the scalars: an unset flag is left out, so a
    create takes the store's default and an update keeps the stored value.
    """
    add_when_argument(parser)
    parser.add_argument(
        "--then", action="append", default=[], metavar="TYPE[:ARG]",
        help="An action, repeatable: skip[:LEDGER], rename:PAYEE, category:LABEL, "
             "notes:TEXT, tags:A,B, book:[LEDGER:]posting|contra:ACCOUNT, "
             "split:PART|PART... (a PART is 50%%, 40.00 or rest, then optional "
             ";category=LABEL ;tags=A,B ;skip=LEDGER,...; exactly one rest)",
    )
    parser.add_argument("--name", help="Display name; empty shows a generated sentence")
    parser.add_argument(
        "--priority", type=int,
        help=f"Lower runs first, {MIN_PRIORITY}..{MAX_PRIORITY} (default {DEFAULT_PRIORITY})",
    )
    parser.add_argument("--note", help="Free text, shown in the settings editor")
    hint = parser.add_mutually_exclusive_group()
    hint.add_argument(
        "--hint", dest="hint", action="store_true", default=None,
        help="What the rule sets is a suggestion: when it is confident, the classifier "
             "may replace its category or payee and add tags",
    )
    hint.add_argument("--no-hint", dest="hint", action="store_false", default=None,
                      help="What the rule sets is final (the default)")


def add_test_arguments(parser: argparse.ArgumentParser) -> None:
    """A made-up transaction's fields, for the two `test` verbs."""
    parser.add_argument("--description", default="", help="The original statement text")
    parser.add_argument("--payee", default="")
    parser.add_argument("--category", default="", help="The source's category")
    parser.add_argument("--subcategory", default="")
    parser.add_argument("--type", default="", dest="txn_type", help="The source's type")
    parser.add_argument(
        "--account", default="",
        help="The source's account: for monarch-api its display name or account id "
             "(a name is matched as its id once Monarch feeds the store)",
    )
    parser.add_argument("--notes", default="", help="The transaction's notes")
    parser.add_argument(
        "--ledger-account", default="", dest="ledger_account",
        help="The account the row books against in the household ledger, "
             "like Assets:Example-Bank:Checking (its import account's mapping)",
    )
    parser.add_argument("--amount", default="0", help="Signed, like -19.99 for a debit")
    parser.add_argument("--tag", action="append", dest="tags",
                        help="Repeatable; a tag the transaction carries")


def rule_test_fields(args: argparse.Namespace) -> dict[str, Any]:
    """The `rules.rule_test_transaction` input an `add_test_arguments` argv names."""
    return {
        "description": args.description,
        "payee": args.payee,
        "category": args.category,
        "subcategory": args.subcategory,
        "type": args.txn_type,
        "account": args.account,
        "notes": args.notes,
        "ledger_account": args.ledger_account,
        "amount": args.amount,
        "tags": args.tags or [],
    }


def rule_summary(rule: dict) -> str:
    """The id and the condition fields and action types, never a value.

    A split reads as `split(N)`, its count of parts: a share or a part's
    category is the user's figure, the count is not.
    """
    fields = ",".join(str(c.get("field")) for c in rule["conditions"])
    actions = ",".join(_action_summary(a) for a in rule["actions"])
    return f"rule id={rule['id']} conditions={fields} actions={actions}"


def _action_summary(action: dict) -> str:
    kind = str(action.get("type"))
    parts = action.get("parts")
    if kind == "split" and isinstance(parts, list):
        return f"split({len(parts)})"
    return kind
