"""Transaction rules: one ordered pass that decides what an import posts to.

Two engines live here. **v2** (`RuleV2`, `classify`, `book_accounts`, the
bottom half of the module) is what the import paths run once
`transaction_rules_v2` is migrated. **v1** (`Rule`, `resolve`, everything
above it) stays for one release only, as the fallback for a database whose v2
migration failed, and goes with the v1 table. The v1 description follows.

A rule says *in this scope, when this field matches this value, do this*. One
transaction is resolved by a single ordered pass over the rules in scope, with
three action slots — `skip`, `posting_account`, `contra_account`. A matching
rule fills its slot only if that slot is still empty, so first match wins **per
slot** and one transaction can take its posting account from one rule and its
contra account from another. A `skip` match ends the pass.

Slots left empty are the caller's problem, deliberately: `resolve` returns
`None` for an unfilled slot rather than inventing the fallback, because the two
import paths have different ones (`Expenses:Uncategorized:{slug}` for the API
sync, a per-file contra account for a CSV import).

Three properties are decisions rather than consequences.

**`resolve` never raises.** It runs per transaction on the sync path, where a
rule-engine exception would fail an import that is otherwise fine. Everything
that can raise happens at write time or at load time instead, and `matches`
answers False for anything it cannot make sense of: a disabled rule, an empty
`match_value`, a `field` or `match_kind` outside its enum. Those are all shapes
the API refuses, so they arrive only from a hand-edited database, and there the
safe answer is that the rule matches nothing. The opposite reading is what
makes them dangerous: an empty `contains` needle matches every transaction, so
reading it literally would re-route a whole import on one bad row.

**There is no `regex` kind, and its absence is load-bearing** (ISSUE-429). It
was specified, and dropped once measurement showed the bound the spec relied on
was not a bound: `(a+)+$` is six characters, so it passed the 200-character
pattern cap unchanged, and matching it against n `a`s followed by a `b` doubles
per character — 1.26s at n=24, about 25 hours at n=40, against a subject cap of
512. A stored pattern would wedge the sync worker on every run, and `resolve`'s
"never raises" would be satisfied by never returning. Re-adding the kind means
a linear-time engine, not a bound: `MAX_SUBJECT_CHARS` cannot be cut far enough
to help, since at n=64 the same pattern is 2^40 times worse than at n=24.
`exact`, `iexact` and `contains` cover every migrated rule and the whole seeded
map, so nothing existing needs it.

**Every subject is truncated to `MAX_SUBJECT_CHARS` before matching**, which
survives the kind that motivated it because it is still right: a category or
payee longer than that is pathological, and the truncation is safe in the only
direction that matters. It can make a `contains` rule stop matching and can
never make one start, and it cannot affect `exact` or `iexact` at all, since a
subject past the cap is longer than any `match_value` the 200-character cap
admits.

**v2** keeps the ordering model and first fill per slot, and splits
classifying from booking. A v2 rule has one or more conditions, all of which
must match, and one or more actions. `classify` is ledger-neutral: it fills
`payee`, `category`, `notes`, `split`, `skip:<ledger>` and `book:<ledger>:<slot>`
slots first fill wins (a hint's `split` excepted), unions `tags` over every matching rule, and ends the pass on a
skip everywhere. `book_accounts` then turns the classification into accounts
for one ledger, where a `book` action beats the category's account whatever
the priority. A `book` for every ledger fills that slot in every ledger, so a
later rule's `book` for one ledger finds it full: that is v1's one posting slot
per run, and it is what makes `v1_to_v2` exact. Conditions read the source's
values only, so one rule's rename never changes what a later rule matches.
Amounts compare as `Decimal` cents on the absolute value, with `direction`
for the sign; an amount of zero is a credit.

Imports only stdlib and its sibling leaves `categories` and `splits` at
import time; the rule test's per-ledger shares reach `intake` from inside
`rule_test_report`.
`validate_rule_fields` reaches `config_store._check_map_account`, and the
account checks `categories` makes reach `config_store._is_account`, through
function-scope imports, so the one beancount account check in the codebase
stays the one this module uses without a module-scope edge into the store.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field as dataclass_field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Container, Iterable, Mapping, Sequence

from .categories import (
    AMOUNT_RE,
    Category,
    _single_line,
    _strict_bool,
    account_for,
    validate_ledger_account,
    validate_ledger_name,
    validate_tag_name,
    with_field,
)
from .splits import SplitPart, parts_from_raw, parts_to_json, validate_parts

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .importers.base import NormalizedTransaction

logger = logging.getLogger(__name__)


FIELDS = ("category", "account", "payee", "notes", "tag")
MATCH_KINDS = ("exact", "iexact", "contains")
ACTIONS = ("posting_account", "contra_account", "skip")
# Provenance, and a rendered badge. `''` is the column default, so a row
# written before a caller had an opinion still validates.
ORIGINS = ("", "seed", "migrated", "user")

MAX_MATCH_VALUE_CHARS = 200
MAX_SUBJECT_CHARS = 512

# How many tags a previewed transaction may carry. The list is walked once per
# rule in scope and its length comes from the caller, and unlike the scalar
# subjects it has no free cut: dropping a tag silently changes which rules
# fire, so an over-long list is refused rather than truncated. Here rather than
# on one front end because all three of them -- `POST
# /config/transaction-rules/test`, `istota money rules test` and `istota-skill
# money transaction-rules test` -- have to answer one input one way, and two of
# three refusing is the state to avoid.
MAX_PREVIEW_TAGS = 50

MIN_PRIORITY = 0
MAX_PRIORITY = 9999
DEFAULT_PRIORITY = 100

# Which NormalizedTransaction attribute each scalar `field` reads. `tag` is
# absent because it matches against a list rather than a single subject.
_SUBJECT_ATTRS = {
    "category": "category",
    "account": "account_name",
    "payee": "payee",
    "notes": "notes",
}

# The columns a rule is written from. `id`, `created_at` and `updated_at` are
# the store's, never a caller's.
RULE_FIELDS = (
    "ledger",
    "source",
    "field",
    "match_kind",
    "match_value",
    "action",
    "target",
    "priority",
    "enabled",
    "origin",
    "note",
)

_REQUIRED_FIELDS = ("field", "match_value", "action")

_FIELD_DEFAULTS: dict[str, Any] = {
    "ledger": "",
    "source": "",
    "match_kind": "iexact",
    "target": "",
    "priority": DEFAULT_PRIORITY,
    "enabled": True,
    "origin": "",
    "note": "",
}


@dataclass(frozen=True)
class Rule:
    """One stored rule, exactly as the table holds it."""

    id: int
    ledger: str
    source: str
    field: str
    match_kind: str
    match_value: str
    action: str
    target: str
    priority: int
    enabled: bool
    origin: str
    note: str


@dataclass(frozen=True)
class CompiledRule:
    """A rule that has been through `compile_rule`.

    It wraps rather than adds, since with `regex` gone there is nothing left to
    precompute. It stays because it is the seam: `compile_rule` is where a row
    whose `match_kind` this release does not know is refused, so a list handed
    to `resolve` holds only rules `matches` can act on, and it is where a
    compiled form would go if a kind that needs one is ever added back.
    """

    rule: Rule

    @property
    def id(self) -> int:
        return self.rule.id

    @property
    def priority(self) -> int:
        return self.rule.priority


@dataclass
class RuleHit:
    """A rule that filled a slot. Never a rule that matched and was shadowed."""

    rule_id: int
    action: str
    target: str


@dataclass
class Resolution:
    skip: bool = False
    posting_account: str | None = None
    contra_account: str | None = None
    hits: list[RuleHit] = dataclass_field(default_factory=list)
    considered: int = 0


# =============================================================================
# Compilation
# =============================================================================


def compile_rule(rule: Rule) -> CompiledRule:
    """Prepare one rule for matching. Raises `ValueError` on a kind it cannot.

    The only way to reach the raise is a row this release has no code for — a
    `regex` row left by a hand edit or by a rollback from a release that has
    the kind back. `validate_rule_fields` refuses the same value at the write
    boundary, so nothing the API stores lands here.
    """
    if rule.match_kind not in MATCH_KINDS:
        raise ValueError(
            f"unknown match_kind {rule.match_kind!r}: expected one of "
            f"{', '.join(MATCH_KINDS)}",
        )
    return CompiledRule(rule=rule)


def compile_rules(rules: Iterable[Rule]) -> list[CompiledRule]:
    """Compile a list, dropping any rule `compile_rule` refuses.

    Order is preserved. A refused row can only come from a hand-edited database
    or a rollback — the API validates at write time — and one of them must not
    fail a sync, so it is logged by id and skipped. The reason goes to DEBUG: a
    warning reaches the operator's log channel, and it would otherwise carry
    the row's `match_value`, which is the user's own financial data.

    Dropping is not uniformly the safe direction, which is worth saying because
    every other refusal in this module is. A dropped `posting_account` rule
    costs a transaction its account and it lands in `Expenses:Uncategorized`,
    where it is visible. A dropped **`skip`** rule imports a transaction the
    user excluded on purpose, which is a wrong number rather than a missing
    one. Dropping still beats failing the whole sync, and a caller that can
    report it on the import result takes `compile_rules_reporting` instead.
    """
    return compile_rules_reporting(rules)[0]


def compile_rules_reporting(
    rules: Iterable[Rule],
) -> tuple[list[CompiledRule], list[int]]:
    """`compile_rules`, and the ids it dropped, in evaluation order.

    A second entry point rather than a wider return on the first, because the
    two callers want different things and neither should carry the other's
    shape: an import path puts the ids on its result — a dropped `skip`
    imports a transaction the user excluded, so a log line nobody reads is not
    enough — while a preview or an editor wants the list and nothing else.
    """
    compiled: list[CompiledRule] = []
    dropped: list[int] = []
    for rule in rules:
        try:
            compiled.append(compile_rule(rule))
        except ValueError as exc:
            dropped.append(rule.id)
            logger.warning("transaction rule %s was skipped as unusable", rule.id)
            logger.debug("transaction rule %s: %s", rule.id, exc)
    return compiled, dropped


# =============================================================================
# Scope and order
# =============================================================================


def sort_key(rule: Rule | CompiledRule | RuleV2 | CompiledRuleV2) -> tuple[int, int]:
    """The whole ordering story: an explicit priority, then the id."""
    return (rule.priority, rule.id)


def in_scope(rule: Rule, ledger: str, source: str) -> bool:
    """Whether a rule applies to a run. `''` on either column means "any"."""
    if rule.ledger and rule.ledger != ledger:
        return False
    if rule.source and rule.source != source:
        return False
    return True


def rules_in_scope(
    rules: Iterable[CompiledRule],
    ledger: str,
    source: str,
) -> list[CompiledRule]:
    """The enabled rules for one run, in evaluation order.

    Disabled rules are dropped here as well as at load time: the editor is the
    one surface that wants them, and it asks the store rather than this module.
    """
    scoped = [c for c in rules if c.rule.enabled and in_scope(c.rule, ledger, source)]
    scoped.sort(key=sort_key)
    return scoped


# =============================================================================
# Matching
# =============================================================================


def _subject_matches(compiled: CompiledRule, subject: Any) -> bool:
    """Match one subject. Takes `Any` because a row can hand it anything.

    A `notes` that came back JSON `null`, or a SQLite `NULL`, is not a string,
    and `resolve` runs on the sync path where a `TypeError` would fail an
    import that is otherwise fine.

    Truncation only ever removes a match. It can make a `contains` rule stop
    matching, and it cannot reach `exact` or `iexact` on any row the write
    boundary admits, since a subject past the cap is 512 characters and
    `match_value` stops at 200, so the two are unequal cut or uncut. That last
    clause is carried by `validate_rule_fields`, not by anything here: a
    hand-edited row whose `match_value` is the first 512 characters of a longer
    subject does match, which is the one direction the cut can add.
    """
    kind = compiled.rule.match_kind
    if kind not in MATCH_KINDS:
        return False
    return _string_matches(kind, compiled.rule.match_value, subject)


def _string_matches(kind: str, value: Any, subject: Any) -> bool:
    """The one string matcher, for v1's three kinds and v2's four ops."""
    if not isinstance(subject, str) or not isinstance(value, str) or not value:
        return False
    subject = subject[:MAX_SUBJECT_CHARS]
    if kind == "exact":
        return subject == value
    if kind == "iexact":
        return subject.lower() == value.lower()
    if kind == "contains":
        return value.lower() in subject.lower()
    if kind == "starts_with":
        return subject.lower().startswith(value.lower())
    return False


def matches(rule: CompiledRule, txn: NormalizedTransaction) -> bool:
    """Whether one rule matches one transaction. Never raises.

    **An empty subject matches nothing**, which is derived rather than
    enforced: `match_value` is required non-empty, and an empty subject is
    unequal to a non-empty value under `exact` and `iexact` and does not
    contain one. The guard that used to say so explicitly is gone with the
    kind that needed it — `^$` was the one thing that could match an empty
    subject. What is enforced, below, is the other half of that reasoning: an
    empty `match_value` is refused here, because `"" in subject` is True and a
    single such row would re-route every transaction in an import.

    Case folding is `.lower()`, not `.casefold()`, because that is what
    `map_monarch_category_with_config` uses and this has to answer the same
    account for the same input. So `STRASSE` does not match `Straße` here, and
    changing it would be a deliberate divergence from the mapping this
    replaces rather than a tidy-up. Nothing is normalized either, so NFC
    `Café` does not match NFD `Café` — also inherited.
    """
    stored = rule.rule
    if not stored.enabled or not stored.match_value:
        return False
    if stored.field == "tag":
        # A list, not any iterable: a bare string is a plausible shape off a
        # database column, and iterating it matches a `contains` rule against
        # single characters.
        tags = getattr(txn, "tags", None)
        if not isinstance(tags, (list, tuple)):
            return False
        return any(_subject_matches(rule, tag) for tag in tags)
    attr = _SUBJECT_ATTRS.get(stored.field)
    if attr is None:
        return False
    return _subject_matches(rule, getattr(txn, attr, ""))


# =============================================================================
# Resolution
# =============================================================================


def resolve(
    txn: NormalizedTransaction,
    rules: Sequence[CompiledRule],
) -> Resolution:
    """Run one ordered pass and report what filled each slot. Never raises.

    `rules` is evaluated in the order given — `rules_in_scope` is what
    establishes it — and the pass does not stop when both slots are full, so
    `considered` is the whole list unless a `skip` ended it early. That costs a
    few comparisons and is what lets a caller ask, afterwards, which rules
    matched into a slot somebody else had already filled.
    """
    resolution = Resolution()
    for compiled in rules:
        resolution.considered += 1
        if not matches(compiled, txn):
            continue
        stored = compiled.rule
        if stored.action == "skip":
            # The slots and the hits go together. A hit is a rule that filled a
            # slot, nothing is posted for a skipped transaction, and a trace
            # naming a posting account beside `skip=True` reads as though one
            # was. What a rule would have done is recoverable by re-running
            # `matches`, which is what the preview surface does.
            resolution.skip = True
            resolution.posting_account = None
            resolution.contra_account = None
            resolution.hits = [RuleHit(stored.id, "skip", "")]
            return resolution
        if stored.action == "posting_account":
            if resolution.posting_account is None:
                resolution.posting_account = stored.target
                resolution.hits.append(RuleHit(stored.id, stored.action, stored.target))
        elif stored.action == "contra_account":
            if resolution.contra_account is None:
                resolution.contra_account = stored.target
                resolution.hits.append(RuleHit(stored.id, stored.action, stored.target))
        # An action outside the enum is ignored, for the reason `matches`
        # refuses an unknown field: it can only have been hand-written.
    return resolution


# =============================================================================
# Write-time validation
# =============================================================================


def validate_rule_fields(fields: dict) -> dict:
    """Validate a complete set of rule fields and return it normalized.

    Complete, not partial: an update merges the stored row with the change and
    validates the result, so that a `skip` action and a target arriving in
    separate requests are still checked against each other.

    Raises `ValueError` — or `config_store.InvalidAccountError`, a subclass of
    it — naming the field at fault. Every caller is a write path.

    `match_value` is stored exactly as given. A value that is only whitespace
    is refused as empty, and otherwise the spaces are the user's and are
    significant to `exact`. So `"  Software  "` is a rule that saves and then
    matches only a category with those spaces, which the editor should show
    rather than silently trim.

    `ledger`, `source` and `note` are deliberately unbounded where
    `match_value` is capped. `match_value` is walked against every subject of
    every transaction in a run, and the cap is what pairs with the subject cap
    to make that cost knowable; these three are only ever compared for equality
    or displayed, the column is `TEXT`, and a ledger name is an operator's own
    configuration.
    """
    from istota.money.config_store import InvalidAccountError, _check_map_account

    unknown = sorted(set(fields) - set(RULE_FIELDS))
    if unknown:
        raise ValueError("unknown rule field(s): " + ", ".join(unknown))
    missing = [key for key in _REQUIRED_FIELDS if key not in fields]
    if missing:
        raise ValueError("missing rule field(s): " + ", ".join(missing))

    out: dict[str, Any] = {**_FIELD_DEFAULTS, **fields}

    for key in ("ledger", "source", "origin", "note"):
        if not isinstance(out[key], str):
            raise ValueError(f"{key} must be a string")

    for key, allowed in (
        ("field", FIELDS),
        ("match_kind", MATCH_KINDS),
        ("action", ACTIONS),
        ("origin", ORIGINS),
    ):
        if out[key] not in allowed:
            raise ValueError(
                f"invalid {key} {out[key]!r}: expected one of {', '.join(allowed)}",
            )

    value = out["match_value"]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("match_value must be a non-empty string")
    if len(value) > MAX_MATCH_VALUE_CHARS:
        raise ValueError(
            f"match_value is longer than {MAX_MATCH_VALUE_CHARS} characters",
        )

    target = out["target"]
    if not isinstance(target, str):
        raise ValueError("target must be a string")
    if out["action"] == "skip":
        if target:
            raise ValueError("a skip rule takes no target")
    else:
        # The label, never `value`: the message is rendered into an HTTP
        # response and onto a terminal, and `compile_rules` two blocks up
        # demotes a `match_value` to DEBUG for the same reason.
        #
        # `_check_map_account` does not keep that bargain — it interpolates
        # `{value!r}` — so its message is replaced rather than propagated.
        # It is shared with the three Monarch map endpoints, whose messages
        # are a settled contract, so the substitution is here rather than
        # there. `InvalidAccountError` is re-raised as itself: `ValueError`
        # would still reach every caller's `except`, but the store and the
        # legacy importer both branch on the subclass.
        try:
            _check_map_account("transaction-rule", "target", target)
        except InvalidAccountError:
            raise InvalidAccountError(
                "target must be a beancount account like "
                "Expenses:Internet-Services",
            ) from None

    _check_priority(out["priority"])

    enabled = out["enabled"]
    if isinstance(enabled, bool):
        out["enabled"] = enabled
    elif isinstance(enabled, int) and enabled in (0, 1):
        out["enabled"] = bool(enabled)
    else:
        # Never `bool(value)`: the CLI and the skill hand through argparse
        # strings, and `bool("false")` is True — a rule the user switched off
        # would stay live, which is the one direction this must not fail in.
        raise ValueError("enabled must be a boolean")

    return {key: out[key] for key in RULE_FIELDS}


def _check_priority(priority: Any) -> int:
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise ValueError(
            f"priority must be an integer between {MIN_PRIORITY} and {MAX_PRIORITY}",
        )
    if not MIN_PRIORITY <= priority <= MAX_PRIORITY:
        raise ValueError(
            f"priority {priority} is outside {MIN_PRIORITY}..{MAX_PRIORITY}",
        )
    return priority


# =============================================================================
# Rules v2
# =============================================================================

FIELDS_V2 = (
    "description", "payee", "category", "subcategory", "type",
    "account", "notes", "tag", "amount", "direction", "ledger_account",
)
STRING_OPS = ("exact", "iexact", "contains", "starts_with")
AMOUNT_OPS = ("eq", "gt", "gte", "lt", "lte", "between")
DIRECTION_OPS = ("is",)
DIRECTIONS = ("debit", "credit")
ACTION_TYPES = ("skip", "rename", "category", "notes", "tags", "book", "split")
BOOK_SLOTS = ("posting", "contra")

OPS_BY_FIELD: dict[str, tuple[str, ...]] = {
    "description": STRING_OPS,
    "payee": STRING_OPS,
    "category": STRING_OPS,
    "subcategory": STRING_OPS,
    "type": ("exact", "iexact"),
    "account": STRING_OPS,
    "notes": STRING_OPS,
    "tag": STRING_OPS,
    "amount": AMOUNT_OPS,
    "direction": DIRECTION_OPS,
    "ledger_account": STRING_OPS,
}

# Which NormalizedTransaction attribute each scalar string field reads. `tag`,
# `amount` and `direction` are not here: they read a list or a number.
_SUBJECT_ATTRS_V2 = {
    "description": "description",
    "payee": "payee",
    "category": "category",
    "subcategory": "subcategory",
    "type": "txn_type",
    "account": "account_name",
    "notes": "notes",
    "ledger_account": "ledger_account",
}

# Bounds on what one rule may carry. A rule is walked once per transaction in
# every run, so each list needs a ceiling the way `match_value` has one.
MAX_CONDITIONS = 20
MAX_ACTIONS = 20
MAX_TAGS_PER_ACTION = 20
MAX_RULE_NAME_CHARS = 120
MAX_PAYEE_CHARS = 120
MAX_NOTES_CHARS = 500

RULE_V2_FIELDS = (
    "name", "source", "priority", "enabled", "origin", "note", "hint",
    "conditions", "actions",
)
_RULE_V2_DEFAULTS: dict[str, Any] = {
    "name": "",
    "source": "",
    "priority": DEFAULT_PRIORITY,
    "enabled": True,
    "origin": "",
    "note": "",
    "hint": False,
}

# (required keys, optional keys) per action type. `ledger` is optional on the
# two ledger actions and means every ledger when absent.
_ACTION_KEYS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "skip": (frozenset({"type"}), frozenset({"ledger"})),
    "rename": (frozenset({"type", "payee"}), frozenset()),
    "category": (frozenset({"type", "category_id"}), frozenset()),
    "notes": (frozenset({"type", "notes"}), frozenset()),
    "tags": (frozenset({"type", "add"}), frozenset()),
    "book": (frozenset({"type", "slot", "account"}), frozenset({"ledger"})),
    "split": (frozenset({"type", "parts"}), frozenset()),
}

_V1_BOOK_SLOTS = {"posting_account": "posting", "contra_account": "contra"}

_CENTS = Decimal("0.01")


@dataclass(frozen=True)
class Condition:
    field: str
    op: str
    # A string, or `{"min": ..., "max": ...}` for `between`. In a
    # `CompiledRuleV2` an amount value is parsed: a `Decimal`, or a
    # `(min, max)` tuple of them.
    value: Any


@dataclass(frozen=True)
class RuleV2:
    """One stored v2 rule. `actions` are the normalized dicts the store holds."""

    id: int
    name: str
    source: str
    priority: int
    enabled: bool
    origin: str
    note: str
    conditions: tuple[Condition, ...]
    actions: tuple[dict, ...]
    # The model may replace what a hint set (`is_hint`); see `intake._firm_slots`.
    hint: bool = False


def is_hint(rule: RuleV2 | CompiledRuleV2) -> bool:
    """Whether what this rule sets is a suggestion the model may overrule.

    A shipped rule is one by definition, flagged or not.
    """
    if isinstance(rule, CompiledRuleV2):
        rule = rule.rule
    return rule.hint or rule.origin == "seed"


def hint_ids(rules: Iterable[RuleV2 | CompiledRuleV2]) -> frozenset[int]:
    """The ids of the hints among `rules`."""
    return frozenset(rule.id for rule in rules if is_hint(rule))


@dataclass(frozen=True)
class CompiledRuleV2:
    """A rule that has been through `compile_rule_v2`, amounts parsed."""

    rule: RuleV2
    conditions: tuple[Condition, ...]

    @property
    def id(self) -> int:
        return self.rule.id

    @property
    def priority(self) -> int:
        return self.rule.priority

    @property
    def enabled(self) -> bool:
        return self.rule.enabled

    @property
    def source(self) -> str:
        return self.rule.source

    @property
    def actions(self) -> tuple[dict, ...]:
        return self.rule.actions


@dataclass(frozen=True)
class SlotHit:
    """A rule that filled a slot, or added tags. Never a shadowed rule.

    `slot` is `skip`, `skip:<ledger>`, `payee`, `category`, `notes`, `tags`,
    `split` or `book:<ledger>:<posting|contra>`, with `''` for every ledger.
    `value` is what the action carried: an account, a payee, a category id,
    the tags, the parts.
    """

    rule_id: int
    slot: str
    value: Any


@dataclass
class Classification:
    skip: bool = False
    skip_ledgers: frozenset[str] = frozenset()
    payee: str | None = None
    category_id: int | None = None
    notes: str | None = None
    tags: tuple[str, ...] = ()
    # (lowercased ledger, or '' for every ledger; 'posting' | 'contra') -> account
    book: dict[tuple[str, str], str] = dataclass_field(default_factory=dict)
    # The row's parts (`core/splits.py`); `()` books the whole amount as one.
    splits: tuple[SplitPart, ...] = ()
    hits: list[SlotHit] = dataclass_field(default_factory=list)
    considered: int = 0


# -----------------------------------------------------------------------------
# Normalization, shared by write-time validation and load-time compilation
# -----------------------------------------------------------------------------


def _parse_amount(value: Any, path: str) -> Decimal:
    if not isinstance(value, str) or not AMOUNT_RE.fullmatch(value):
        raise with_field(
            ValueError("an amount is a number with at most two decimal places, like 19.99"),
            path,
        )
    return Decimal(value)


def _normalize_condition(raw: Any, path: str) -> dict:
    """One condition as the store holds it. Values are kept as written."""
    if not isinstance(raw, dict):
        raise with_field(
            ValueError("a condition must be an object with field, op and value"), path,
        )
    unknown = sorted(str(key) for key in set(raw) - {"field", "op", "value"})
    if unknown:
        raise with_field(
            ValueError("unknown condition key(s): " + ", ".join(unknown)), path,
        )
    for key in ("field", "op", "value"):
        if key not in raw:
            raise with_field(ValueError(f"a condition needs {key}"), f"{path}.{key}")

    field_name = raw["field"]
    if not isinstance(field_name, str) or field_name not in OPS_BY_FIELD:
        raise with_field(
            ValueError(f"field must be one of {', '.join(FIELDS_V2)}"), f"{path}.field",
        )
    op = raw["op"]
    allowed = OPS_BY_FIELD[field_name]
    if not isinstance(op, str) or op not in allowed:
        raise with_field(
            ValueError(f"{field_name} takes one of {', '.join(allowed)}"), f"{path}.op",
        )

    value = raw["value"]
    value_path = f"{path}.value"
    if field_name == "amount" and op == "between":
        if not isinstance(value, dict):
            raise with_field(ValueError("between takes a min and a max"), value_path)
        unknown = sorted(str(key) for key in set(value) - {"min", "max"})
        if unknown:
            raise with_field(ValueError("between takes a min and a max only"), value_path)
        bounds = []
        for key in ("min", "max"):
            if key not in value:
                raise with_field(ValueError(f"between needs a {key}"), f"{value_path}.{key}")
            bounds.append(_parse_amount(value[key], f"{value_path}.{key}"))
        if bounds[0] > bounds[1]:
            raise with_field(ValueError("the minimum is above the maximum"), value_path)
        value = {"min": value["min"], "max": value["max"]}
    elif field_name == "amount":
        _parse_amount(value, value_path)
    elif field_name == "direction":
        if not isinstance(value, str) or value not in DIRECTIONS:
            raise with_field(
                ValueError(f"direction is one of {', '.join(DIRECTIONS)}"), value_path,
            )
    else:
        # Stored exactly as given, as v1's `match_value` is: the spaces are
        # significant to `exact`.
        if not isinstance(value, str) or not value.strip():
            raise with_field(ValueError("the value must be non-empty text"), value_path)
        if len(value) > MAX_MATCH_VALUE_CHARS:
            raise with_field(
                ValueError(f"the value is longer than {MAX_MATCH_VALUE_CHARS} characters"),
                value_path,
            )
    return {"field": field_name, "op": op, "value": value}


def _compiled_condition(normalized: dict) -> Condition:
    value = normalized["value"]
    if normalized["field"] == "amount":
        if normalized["op"] == "between":
            value = (Decimal(value["min"]), Decimal(value["max"]))
        else:
            value = Decimal(value)
    return Condition(normalized["field"], normalized["op"], value)


def _action_ledger(value: Any, path: str) -> str:
    if value == "":
        return ""
    try:
        return validate_ledger_name(value, "ledger")
    except ValueError as exc:
        raise with_field(exc, path) from None


def _one_line(value: Any, path: str, label: str, limit: int) -> str:
    try:
        return _single_line(value, label, required=True, limit=limit)
    except ValueError as exc:
        raise with_field(exc, path) from None


def _normalize_action(
    raw: Any, path: str, category_ids: Container[int] | None,
) -> dict:
    """One action as the store holds it. `category_ids=None` skips the
    membership check, which is a write-time question, not a load-time one."""
    if not isinstance(raw, dict):
        raise with_field(ValueError("an action must be an object with a type"), path)
    kind = raw.get("type")
    if not isinstance(kind, str) or kind not in _ACTION_KEYS:
        raise with_field(
            ValueError(f"type must be one of {', '.join(ACTION_TYPES)}"), f"{path}.type",
        )
    required, optional = _ACTION_KEYS[kind]
    unknown = sorted(str(key) for key in set(raw) - required - optional)
    if unknown:
        raise with_field(
            ValueError(f"unknown key(s) for a {kind} action: " + ", ".join(unknown)), path,
        )
    for key in sorted(required):
        if key not in raw:
            raise with_field(ValueError(f"a {kind} action needs {key}"), f"{path}.{key}")

    if kind == "skip":
        return {"type": "skip", "ledger": _action_ledger(raw.get("ledger", ""), f"{path}.ledger")}
    if kind == "rename":
        return {"type": "rename", "payee": _one_line(raw["payee"], f"{path}.payee", "payee", MAX_PAYEE_CHARS)}
    if kind == "notes":
        return {"type": "notes", "notes": _one_line(raw["notes"], f"{path}.notes", "notes", MAX_NOTES_CHARS)}
    if kind == "category":
        category_id = raw["category_id"]
        if isinstance(category_id, bool) or not isinstance(category_id, int):
            raise with_field(ValueError("category_id must be a category id"), f"{path}.category_id")
        if category_ids is not None and category_id not in category_ids:
            raise with_field(ValueError("there is no category with that id"), f"{path}.category_id")
        return {"type": "category", "category_id": category_id}
    if kind == "tags":
        add = raw["add"]
        if not isinstance(add, list) or not add:
            raise with_field(ValueError("add must be a list of tag names"), f"{path}.add")
        if len(add) > MAX_TAGS_PER_ACTION:
            raise with_field(
                ValueError(f"one action adds at most {MAX_TAGS_PER_ACTION} tags"), f"{path}.add",
            )
        names = [validate_tag_name(name, f"{path}.add[{i}]") for i, name in enumerate(add)]
        return {"type": "tags", "add": list(dict.fromkeys(names))}
    if kind == "split":
        # The same static checks a user's split meets on reclassify.
        parts = validate_parts(raw["parts"], category_ids=category_ids, path=f"{path}.parts")
        return {"type": "split", "parts": parts}
    # book
    ledger = _action_ledger(raw.get("ledger", ""), f"{path}.ledger")
    slot = raw["slot"]
    if not isinstance(slot, str) or slot not in BOOK_SLOTS:
        raise with_field(ValueError(f"slot must be one of {', '.join(BOOK_SLOTS)}"), f"{path}.slot")
    try:
        account = validate_ledger_account(raw["account"], "account")
    except ValueError as exc:
        raise with_field(exc, f"{path}.account") from None
    return {"type": "book", "ledger": ledger, "slot": slot, "account": account}


def slot_of(action: dict) -> str:
    kind = action["type"]
    if kind == "skip":
        return f"skip:{action['ledger']}" if action["ledger"] else "skip"
    if kind == "book":
        return f"book:{action['ledger']}:{action['slot']}"
    return {
        "rename": "payee", "category": "category", "notes": "notes", "tags": "tags",
        "split": "split",
    }[kind]


def _rule_list(fields: dict, key: str, noun: str, limit: int) -> list:
    items = fields.get(key)
    if not isinstance(items, list) or not items:
        raise with_field(ValueError(f"a rule needs at least one {noun}"), key)
    if len(items) > limit:
        raise with_field(ValueError(f"a rule takes at most {limit} {noun}s"), key)
    return items


# -----------------------------------------------------------------------------
# Write-time validation
# -----------------------------------------------------------------------------


def validate_rule_v2(fields: dict, *, category_ids: Container[int]) -> dict:
    """Validate a whole v2 rule and return it normalized.

    Whole, because a PUT replaces the rule. Raises `ValueError`, or
    `config_store.InvalidAccountError` for a `book` account, with a `field`
    attribute holding the path into the submitted body
    (`conditions[1].value`, `actions[0].account`). Messages never echo a
    submitted value.

    Ledger names in actions and tag names are lowercased; payees, notes and
    the rule name are trimmed; condition values are kept as written, as v1's
    `match_value` is. Two actions filling one slot are refused, because which
    one applied would then be an accident of list order, and so is a skip
    everywhere alongside any other action, since nothing else would apply.
    """
    if not isinstance(fields, dict):
        raise ValueError("a rule must be an object")
    unknown = sorted(str(key) for key in set(fields) - set(RULE_V2_FIELDS))
    if unknown:
        raise ValueError("unknown rule field(s): " + ", ".join(unknown))

    out: dict[str, Any] = {**_RULE_V2_DEFAULTS, **fields}
    out["name"] = _single_line(out["name"], "name", required=False, limit=MAX_RULE_NAME_CHARS)
    for key in ("source", "note"):
        if not isinstance(out[key], str):
            raise with_field(ValueError(f"{key} must be text"), key)
    if out["origin"] not in ORIGINS:
        raise with_field(
            ValueError("origin must be one of " + ", ".join(repr(o) for o in ORIGINS)), "origin",
        )
    try:
        _check_priority(out["priority"])
    except ValueError as exc:
        raise with_field(exc, "priority") from None
    out["enabled"] = _strict_bool(out["enabled"], "enabled")
    out["hint"] = _strict_bool(out["hint"], "hint")

    conditions = _rule_list(out, "conditions", "condition", MAX_CONDITIONS)
    out["conditions"] = [
        _normalize_condition(raw, f"conditions[{i}]") for i, raw in enumerate(conditions)
    ]

    actions = _rule_list(out, "actions", "action", MAX_ACTIONS)
    normalized = [
        _normalize_action(raw, f"actions[{i}]", category_ids) for i, raw in enumerate(actions)
    ]
    seen: set[str] = set()
    for i, action in enumerate(normalized):
        slot = slot_of(action)
        if slot in seen:
            raise with_field(
                ValueError("two actions in this rule fill the same slot"), f"actions[{i}]",
            )
        seen.add(slot)
    if "skip" in seen and len(normalized) > 1:
        raise with_field(
            ValueError("a rule that skips everywhere takes no other action"), "actions",
        )
    if "split" in seen and out["hint"]:
        # A split's share is a figure the user reports; only a firm rule sets one.
        raise with_field(ValueError("a rule with a split cannot be a hint"), "hint")
    out["actions"] = normalized

    return {key: out[key] for key in RULE_V2_FIELDS}


def conditions_key(conditions: Iterable[Condition | dict]) -> str:
    """The canonical form of a condition list, for the store's unique index.

    Sorted keys, conditions sorted by `(field, op, value)`, values as written,
    so the same conditions in another order or with their keys in another
    order give the same key, and `Acme` and `acme` do not.
    """
    items = []
    for condition in conditions:
        if isinstance(condition, Condition):
            items.append({"field": condition.field, "op": condition.op, "value": condition.value})
        else:
            items.append({
                "field": condition["field"], "op": condition["op"], "value": condition["value"],
            })
    items.sort(key=lambda item: (
        str(item["field"]),
        str(item["op"]),
        json.dumps(item["value"], sort_keys=True, ensure_ascii=False),
    ))
    return json.dumps(items, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def v1_to_v2(rule: Rule, *, category_id: int | None = None) -> dict:
    """One v1 row as the v2 rule the migration writes, keeping its id.

    A seed row becomes a category rule, so it needs the id of the category
    the migration created for its target. Every other row keeps its account
    as a `book` action naming the v1 rule's ledger, lowercased, because v1
    compared ledger scope case-insensitively at load.
    """
    condition = {"field": rule.field, "op": rule.match_kind, "value": rule.match_value}
    ledger = rule.ledger.lower()
    if rule.origin == "seed":
        if category_id is None:
            raise ValueError("a seed rule becomes a category rule and needs its category_id")
        action: dict = {"type": "category", "category_id": category_id}
    elif category_id is not None:
        raise ValueError("only a seed rule becomes a category rule")
    elif rule.action == "skip":
        action = {"type": "skip", "ledger": ledger}
    elif rule.action in _V1_BOOK_SLOTS:
        action = {
            "type": "book",
            "ledger": ledger,
            "slot": _V1_BOOK_SLOTS[rule.action],
            "account": rule.target,
        }
    else:
        raise ValueError(f"transaction rule {rule.id} has an action v2 does not know")
    return {
        "id": rule.id,
        "name": "",
        "source": rule.source,
        "priority": rule.priority,
        "enabled": rule.enabled,
        "origin": rule.origin,
        "note": rule.note,
        "hint": False,
        "conditions": [condition],
        "actions": [action],
    }


def to_rule_v2(fields: dict) -> RuleV2:
    """A stored or `v1_to_v2` / `validate_rule_v2` dict as the engine's `RuleV2`."""
    return RuleV2(
        id=fields["id"],
        name=fields["name"],
        source=fields["source"],
        priority=fields["priority"],
        enabled=bool(fields["enabled"]),
        origin=fields["origin"],
        note=fields["note"],
        conditions=tuple(
            Condition(c.get("field"), c.get("op"), c.get("value"))
            if isinstance(c, dict) else c
            for c in fields["conditions"]
        ),
        actions=tuple(fields["actions"]),
        hint=bool(fields.get("hint", False)),
    )


# -----------------------------------------------------------------------------
# The v1 row shape, for the compatibility views
# -----------------------------------------------------------------------------
#
# `config_store`'s dict views (`get_category_map` and friends) read and write
# the v2 rules that have a v1 row: one condition v1 knows and one `book` or
# `skip` action.


def _v1_condition(condition: Any) -> tuple[str, str, str] | None:
    if isinstance(condition, Condition):
        field_name, op, value = condition.field, condition.op, condition.value
    elif isinstance(condition, dict):
        field_name, op, value = condition.get("field"), condition.get("op"), condition.get("value")
    else:
        return None
    if field_name not in FIELDS or op not in MATCH_KINDS or not isinstance(value, str):
        return None
    return field_name, op, value


_V2_BOOK_ACTIONS = {slot: action for action, slot in _V1_BOOK_SLOTS.items()}


def rule_v2_as_v1_dict(rule: dict) -> dict | None:
    """A stored v2 rule as a v1 row, or None when v1 has no row for it.

    v1 has a row for one condition v1 knows and one `book` or `skip` action.
    """
    if len(rule["conditions"]) != 1 or len(rule["actions"]) != 1:
        return None
    condition = _v1_condition(rule["conditions"][0])
    action = rule["actions"][0]
    if condition is None or action.get("type") not in ("book", "skip"):
        return None
    out = {"id": rule["id"], "ledger": action.get("ledger", "")}
    out["source"] = rule["source"]
    out["field"], out["match_kind"], out["match_value"] = condition
    if action["type"] == "skip":
        out["action"], out["target"] = "skip", ""
    else:
        out["action"], out["target"] = _V2_BOOK_ACTIONS[action["slot"]], action["account"]
    for key in ("priority", "enabled", "origin", "note", "created_at", "updated_at"):
        out[key] = rule[key]
    return out


# -----------------------------------------------------------------------------
# Compilation and scope
# -----------------------------------------------------------------------------


def compile_rule_v2(rule: RuleV2) -> CompiledRuleV2:
    """Check one stored rule and parse its amounts. Raises `ValueError`.

    The same normalizers as `validate_rule_v2`, so a row the API wrote always
    compiles, and a hand-edited or rolled-back row this release cannot act on
    is refused whole rather than run in part.
    """
    if not rule.conditions:
        raise ValueError("a rule needs at least one condition")
    if not rule.actions:
        raise ValueError("a rule needs at least one action")
    compiled = []
    for i, condition in enumerate(rule.conditions):
        if not isinstance(condition, Condition):
            raise ValueError(f"conditions[{i}] is not a condition")
        normalized = _normalize_condition(
            {"field": condition.field, "op": condition.op, "value": condition.value},
            f"conditions[{i}]",
        )
        compiled.append(_compiled_condition(normalized))
    for i, action in enumerate(rule.actions):
        _normalize_action(action, f"actions[{i}]", None)
    return CompiledRuleV2(rule=rule, conditions=tuple(compiled))


def compile_conditions(conditions: Any) -> tuple[Condition, ...]:
    """Validate and compile a submitted condition list alone. Raises `ValueError`.

    For the editor's preview, which matches a rule that may have no actions
    yet. Errors carry the same `conditions[i]...` paths `validate_rule_v2` gives.
    """
    items = _rule_list({"conditions": conditions}, "conditions", "condition", MAX_CONDITIONS)
    return tuple(
        _compiled_condition(_normalize_condition(raw, f"conditions[{i}]"))
        for i, raw in enumerate(items)
    )


def compile_rules_v2_reporting(
    rules: Iterable[RuleV2],
) -> tuple[list[CompiledRuleV2], list[int]]:
    """Compile a list, dropping and reporting the ids `compile_rule_v2` refuses.

    Logged by id at WARNING and with the reason at DEBUG only, as v1 does: the
    reason can carry a condition value, which is the user's financial data.
    """
    compiled: list[CompiledRuleV2] = []
    dropped: list[int] = []
    for rule in rules:
        try:
            compiled.append(compile_rule_v2(rule))
        except ValueError as exc:
            dropped.append(rule.id)
            logger.warning("transaction rule %s was skipped as unusable", rule.id)
            logger.debug("transaction rule %s: %s", rule.id, exc)
    return compiled, dropped


def rules_v2_in_scope(rules: Iterable[CompiledRuleV2], source: str) -> list[CompiledRuleV2]:
    """The enabled rules for one source, in `(priority, id)` order.

    No ledger argument: a v2 rule has no ledger scope, and its ledger effects
    are actions that `book_accounts` and `skipped_in` read per ledger.
    """
    scoped = [c for c in rules if c.enabled and (not c.source or c.source == source)]
    scoped.sort(key=sort_key)
    return scoped


# -----------------------------------------------------------------------------
# Matching
# -----------------------------------------------------------------------------


def _amount_subject(amount: Any) -> Decimal | None:
    """`abs(amount)` in cents, or None for anything that is not a finite number.

    Through `str` so a float compares as the number it prints as: `0.1 + 0.2`
    becomes 0.30, never 0.3000000000000000444.
    """
    if isinstance(amount, bool) or not isinstance(amount, (int, float, Decimal)):
        return None
    try:
        value = Decimal(str(amount))
        if not value.is_finite():
            return None
        return abs(value).quantize(_CENTS, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None


def _amount_matches(op: str, value: Any, subject: Decimal) -> bool:
    if op == "between":
        if not (
            isinstance(value, tuple)
            and len(value) == 2
            and all(isinstance(bound, Decimal) for bound in value)
        ):
            return False
        return value[0] <= subject <= value[1]
    if not isinstance(value, Decimal):
        return False
    if op == "eq":
        return subject == value
    if op == "gt":
        return subject > value
    if op == "gte":
        return subject >= value
    if op == "lt":
        return subject < value
    if op == "lte":
        return subject <= value
    return False


def _condition_matches(condition: Condition, txn: NormalizedTransaction) -> bool:
    field_name = condition.field
    op = condition.op
    if not isinstance(field_name, str) or op not in OPS_BY_FIELD.get(field_name, ()):
        return False
    if field_name == "tag":
        # A list, not any iterable: iterating a bare string would match a
        # `contains` condition against single characters.
        tags = getattr(txn, "tags", None)
        if not isinstance(tags, (list, tuple)):
            return False
        return any(_string_matches(op, condition.value, tag) for tag in tags)
    if field_name in ("amount", "direction"):
        amount = getattr(txn, "amount", None)
        subject = _amount_subject(amount)
        if subject is None:
            return False
        if field_name == "amount":
            return _amount_matches(op, condition.value, subject)
        # Zero is a credit: `amount < 0` is false for it.
        direction = "debit" if amount < 0 else "credit"
        return condition.value == direction
    attr = _SUBJECT_ATTRS_V2[field_name]
    return _string_matches(op, condition.value, getattr(txn, attr, ""))


def matches_v2(rule: CompiledRuleV2, txn: NormalizedTransaction) -> bool:
    """Whether every condition of one rule matches. Never raises.

    A rule with no conditions matches nothing, though `all([])` is True: one
    such hand-edited row would otherwise capture every transaction.
    Conditions read the source's values only, never another rule's output.
    """
    if not rule.enabled or not rule.conditions:
        return False
    return all(_condition_matches(condition, txn) for condition in rule.conditions)


# -----------------------------------------------------------------------------
# Classification and booking
# -----------------------------------------------------------------------------


def _apply_action(
    cls: Classification,
    action: dict,
    rule_id: int,
    skip_ledgers: set[str],
    tags: set[str],
    book_owner: dict[tuple[str, str], int],
    hint: bool = False,
) -> None:
    """Fill one slot if it is still empty. Ignores a shape it cannot read.

    A hint's `split` is ignored: a split comes only from a firm rule or the user.
    """
    kind = action.get("type")
    if kind == "split":
        if hint or cls.splits:
            return
        try:
            parts = parts_from_raw(action.get("parts"))
        except ValueError:
            return
        if parts:
            cls.splits = parts
            cls.hits.append(SlotHit(rule_id, "split", action["parts"]))
        return
    if kind == "skip":
        ledger = action.get("ledger")
        if isinstance(ledger, str) and ledger and ledger.lower() not in skip_ledgers:
            skip_ledgers.add(ledger.lower())
            cls.hits.append(SlotHit(rule_id, f"skip:{ledger.lower()}", ""))
    elif kind == "rename":
        payee = action.get("payee")
        if cls.payee is None and isinstance(payee, str) and payee:
            cls.payee = payee
            cls.hits.append(SlotHit(rule_id, "payee", payee))
    elif kind == "notes":
        notes = action.get("notes")
        if cls.notes is None and isinstance(notes, str) and notes:
            cls.notes = notes
            cls.hits.append(SlotHit(rule_id, "notes", notes))
    elif kind == "category":
        category_id = action.get("category_id")
        if (
            cls.category_id is None
            and isinstance(category_id, int)
            and not isinstance(category_id, bool)
        ):
            cls.category_id = category_id
            cls.hits.append(SlotHit(rule_id, "category", category_id))
    elif kind == "tags":
        add = action.get("add")
        if isinstance(add, (list, tuple)):
            names = tuple(name.lower() for name in add if isinstance(name, str) and name)
            if names:
                tags.update(names)
                cls.hits.append(SlotHit(rule_id, "tags", names))
    elif kind == "book":
        ledger = action.get("ledger", "")
        slot = action.get("slot")
        account = action.get("account")
        if not isinstance(ledger, str) or slot not in BOOK_SLOTS:
            return
        if not isinstance(account, str) or not account:
            return
        key = (ledger.lower(), slot)
        if key in cls.book:
            return
        # A book for every ledger fills this slot in every ledger, so an
        # earlier rule's global book leaves nothing for a later ledger book.
        # That is v1's single slot per run, and what keeps the migration exact.
        global_key = ("", slot)
        if key != global_key and book_owner.get(global_key, rule_id) != rule_id:
            return
        cls.book[key] = account
        book_owner[key] = rule_id
        cls.hits.append(SlotHit(rule_id, f"book:{key[0]}:{slot}", account))


def classify(txn: NormalizedTransaction, rules: Sequence[CompiledRuleV2]) -> Classification:
    """The single ordered pass, ledger-neutral. Never raises.

    `rules` is evaluated in the order given; `rules_v2_in_scope` establishes
    it. First fill wins per slot, tags accumulate, and a skip everywhere ends
    the pass and clears every other slot, as v1's skip did. A ledger skip only
    fills `skip:<ledger>`: the caller asks `skipped_in` before booking. A
    `split` fills its slot like `category`, from firm rules only (`is_hint`).
    """
    cls = Classification()
    skip_ledgers: set[str] = set()
    tags: set[str] = set()
    book_owner: dict[tuple[str, str], int] = {}
    for compiled in rules:
        cls.considered += 1
        if not matches_v2(compiled, txn):
            continue
        actions = [action for action in compiled.actions if isinstance(action, dict)]
        if any(a.get("type") == "skip" and a.get("ledger", "") == "" for a in actions):
            return Classification(
                skip=True,
                hits=[SlotHit(compiled.id, "skip", "")],
                considered=cls.considered,
            )
        hint = is_hint(compiled)
        for action in actions:
            _apply_action(cls, action, compiled.id, skip_ledgers, tags, book_owner, hint)
    cls.skip_ledgers = frozenset(skip_ledgers)
    cls.tags = tuple(sorted(tags))
    return cls


def skipped_in(cls: Classification, ledger: str) -> bool:
    """Whether the transaction is kept out of `ledger`, by either kind of skip."""
    return cls.skip or ledger.lower() in cls.skip_ledgers


def posting_overridden(cls: Classification, ledger: str) -> bool:
    """Whether a `book` action, not the category, decides `ledger`'s posting."""
    return _booked(cls.book, ledger.lower(), "posting") is not None


def hit_applies_to(slot: str, ledger: str) -> bool:
    """Whether a filled slot has any effect on a run for `ledger`.

    `book:<ledger>:<slot>` and `skip:<ledger>` act in one ledger only; every
    other slot (payee, category, notes, tags, and the ledger-less forms)
    acts in all of them.
    """
    kind, _, rest = slot.partition(":")
    if kind == "skip" and rest:
        return rest == ledger.lower()
    if kind == "book":
        return rest.partition(":")[0] in ("", ledger.lower())
    return True


def _booked(book: Mapping[tuple[str, str], str], ledger_key: str, slot: str) -> str | None:
    account = book.get((ledger_key, slot))
    if account is None:
        account = book.get(("", slot))
    return account


def _is_inflow(txn) -> bool:
    """Money coming in: a positive amount. A missing or non-numeric amount is not."""
    try:
        return float(getattr(txn, "amount", 0) or 0) > 0
    except (TypeError, ValueError):
        return False


def book_accounts(
    cls: Classification,
    txn: NormalizedTransaction,
    *,
    ledger: str,
    categories: Mapping[int, Category],
    fallback_contra: str,
) -> tuple[str, str]:
    """`(posting, contra)` for one ledger. Never raises.

    Posting: a `book` for this ledger, then one for every ledger, then the
    category's account for this ledger, then the uncategorized fallbacks the
    import paths have always ended on. A `category_id` with no category
    (deleted outside the API) falls through to those; the caller reports it.
    Contra: a `book` for this ledger, then for every ledger, then
    `fallback_contra`. Ledgers compare lowercased.
    """
    from .transactions import uncategorized_account

    ledger_key = ledger.lower()
    posting = _booked(cls.book, ledger_key, "posting")
    if posting is None:
        category = categories.get(cls.category_id) if cls.category_id is not None else None
        if category is not None:
            posting = account_for(category, ledger)
        else:
            inflow = _is_inflow(txn)
            source_category = getattr(txn, "category", "")
            if isinstance(source_category, str) and source_category:
                posting = uncategorized_account(source_category, inflow=inflow)
            else:
                posting = "Income:Uncategorized" if inflow else "Expenses:Uncategorized"
    contra = _booked(cls.book, ledger_key, "contra")
    if contra is None:
        contra = fallback_contra
    return posting, contra


# -----------------------------------------------------------------------------
# Testing a made-up transaction
# -----------------------------------------------------------------------------
#
# One implementation behind `POST /config/transaction-rules/test`, `istota
# money rules test` and the skill's `transaction-rules test`, so the three
# answer one input one way. The loading half is `transactions.run_rule_test`.

RULE_TEST_SUBJECTS = (
    "description", "payee", "category", "subcategory", "type", "account", "notes",
    "ledger_account",
)
_RULE_TEST_AMOUNT_RE = re.compile(r"-?[0-9]{1,12}(?:\.[0-9]{1,2})?")


def rule_test_transaction(fields: Mapping[str, Any]) -> NormalizedTransaction:
    """The transaction a rule test is scored against, from its input fields.

    Subjects are cut to `MAX_SUBJECT_CHARS`, which changes no answer. The tag
    list is refused past `MAX_PREVIEW_TAGS` rather than cut, since dropping a
    tag changes which rules fire. Raises `ValueError` with a `field`.
    """
    from datetime import date

    from .importers.base import NormalizedTransaction

    cap = MAX_SUBJECT_CHARS
    subjects = {}
    for key in RULE_TEST_SUBJECTS:
        raw = fields.get(key, "")
        if not isinstance(raw, str):
            raise with_field(ValueError(f"{key} must be a string"), key)
        subjects[key] = raw[:cap]

    tags = fields.get("tags")
    if tags is None:
        tags = []
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise with_field(ValueError("tags must be a list of strings"), "tags")
    if len(tags) > MAX_PREVIEW_TAGS:
        raise with_field(ValueError(f"tags: at most {MAX_PREVIEW_TAGS} entries"), "tags")

    amount = fields.get("amount", "0")
    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
        amount = str(amount)
    if not isinstance(amount, str) or not _RULE_TEST_AMOUNT_RE.fullmatch(amount):
        raise with_field(
            ValueError("amount is a number with at most two decimal places, like -19.99"),
            "amount",
        )

    return NormalizedTransaction(
        date=date.today(),
        amount=Decimal(amount),
        payee=subjects["payee"],
        category=subjects["category"],
        account_name=subjects["account"],
        notes=subjects["notes"],
        tags=[tag[:cap] for tag in tags],
        description=subjects["description"],
        subcategory=subjects["subcategory"],
        txn_type=subjects["type"].lower(),
        ledger_account=subjects["ledger_account"],
    )


def _slot_holder(cls: Classification, slot: str) -> int | None:
    """The rule that filled a slot, counting a global book as filling every ledger's."""
    for hit in cls.hits:
        if hit.slot == slot:
            return hit.rule_id
    if slot.startswith("book:"):
        _, _, book_slot = slot.split(":", 2)
        for hit in cls.hits:
            if hit.slot == f"book::{book_slot}":
                return hit.rule_id
    return None


def rule_trace(
    txn: NormalizedTransaction, scoped: Sequence[CompiledRuleV2], cls: Classification,
) -> list[dict]:
    """One line per enabled rule in scope: what each action did, or why not.

    `Classification.hits` lists only the actions that filled a slot, so an
    action that matched into a slot already taken is recovered by re-running
    `matches_v2` and naming the slot's holder. A skip everywhere replaces the
    hits wholesale, so a rule that matched before it is `superseded_by_skip`,
    not shadowed by nobody. A hint's split action is `ignored` with
    `reason: "hint"`, since `classify` never applies it.
    """
    trace = []
    for index, compiled in enumerate(scoped):
        rule = compiled.rule
        actions = []
        if index >= cls.considered:
            outcome = "not_evaluated"
        elif not matches_v2(compiled, txn):
            outcome = "no_match"
        elif cls.skip and cls.hits and cls.hits[0].rule_id != rule.id:
            outcome = "superseded_by_skip"
        else:
            own = {hit.slot for hit in cls.hits if hit.rule_id == rule.id}
            for action in rule.actions:
                try:
                    slot = slot_of(action)
                except (KeyError, TypeError):
                    actions.append({"slot": None, "outcome": "ignored", "shadowed_by": None})
                    continue
                if slot in own:
                    actions.append({"slot": slot, "outcome": "applied", "shadowed_by": None})
                elif slot == "split" and is_hint(rule):
                    actions.append({
                        "slot": slot, "outcome": "ignored", "shadowed_by": None, "reason": "hint",
                    })
                else:
                    actions.append({
                        "slot": slot, "outcome": "shadowed",
                        "shadowed_by": _slot_holder(cls, slot),
                    })
            applied = sum(a["outcome"] == "applied" for a in actions)
            if applied == len(actions):
                outcome = "applied"
            elif applied == 0:
                outcome = "shadowed"
            else:
                outcome = "partly_applied"
        trace.append({
            "rule_id": rule.id,
            "name": rule.name,
            "priority": rule.priority,
            "source": rule.source,
            "origin": rule.origin,
            "hint": is_hint(rule),
            "conditions": [
                {"field": c.field, "op": c.op, "value": c.value} for c in rule.conditions
            ],
            "actions": list(rule.actions),
            "outcome": outcome,
            "slots": actions,
        })
    return trace


def rule_test_report(
    txn: NormalizedTransaction,
    scoped: Sequence[CompiledRuleV2],
    *,
    categories: Mapping[int, Category],
    ledger: str,
    dropped: list[int],
    routes: Sequence[dict] | None = None,
    ledgers: Iterable[Any] = (),
) -> dict:
    """Classify `txn`, book it for `ledger`, and describe both with the trace.

    `booking` is None when the transaction is skipped in that ledger. Its
    contra is None when no rule set one: the fallback is the import's (a
    profile's `default_account`, a file's `--account`), and `contra_source`
    says which of the two applies, so a null is not read as a defect.
    `dropped` names the rules that would not compile, since a dropped skip
    imports a transaction the user excluded on purpose.

    With `routes` (`config_store.list_ledger_settings`), `shares` is each
    ledger's postings as an import would book them (`intake.rule_test_shares`,
    the booking's own planning), so a split's share per ledger is visible;
    None without.
    """
    from .categories import category_label

    cls = classify(txn, scoped)
    shares = None
    if routes is not None:
        from .intake import rule_test_shares

        shares = rule_test_shares(
            cls, txn, routes=routes, ledgers=ledgers, categories=categories,
        )
    hints = hint_ids(scoped)
    booking = None
    if not skipped_in(cls, ledger):
        posting, contra = book_accounts(
            cls, txn, ledger=ledger, categories=categories, fallback_contra="",
        )
        booking = {
            "posting": posting,
            "contra": contra or None,
            "contra_source": "rule" if contra else "import_default",
        }
    category = categories.get(cls.category_id) if cls.category_id is not None else None
    return {
        "classification": {
            "skip": cls.skip,
            "skip_ledgers": sorted(cls.skip_ledgers),
            "payee": cls.payee,
            "category_id": cls.category_id,
            "category_label": category_label(category) if category is not None else None,
            "notes": cls.notes,
            "tags": list(cls.tags),
            "splits": json.loads(parts_to_json(cls.splits)),
            "considered": cls.considered,
            "hits": [
                {"rule_id": h.rule_id, "slot": h.slot, "value": h.value,
                 "hint": h.rule_id in hints}
                for h in cls.hits
            ],
        },
        "booking": booking,
        "shares": shares,
        "trace": rule_trace(txn, scoped, cls),
        "dropped": dropped,
    }
