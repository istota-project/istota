"""Transaction operations: category mapping, beancount formatting, ledger writes, config parsing.

Import/sync logic lives in core.importers.* — this module re-exports the public
functions for backward compatibility with CLI, API, and tests.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import stat
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, Sequence


from istota.lib.atomic_write import replace_at

from .dedup import (
    BUSINESS_INCOME_REVERSAL_NARRATION,
    BUSINESS_TAG_REMOVED_NARRATION,
    CATEGORY_CHANGE_NARRATION,
    LEDGER_HEADER_RE,
    compute_transaction_hash,
    is_sync_correction,
    ledger_transaction_counts,
    narration_end,
    payee_spellings,
)
from .ids import new_txn_id
from .models import (
    MonarchConfig,
    MonarchCredentials,
    MonarchProfile,
    MonarchSyncSettings,
    MonarchTagFilters,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    # `importers/__init__` imports this module at module scope, so a runtime
    # import of anything under `.importers` here would be a cycle. Every
    # runtime use below is function-scope for that reason.
    from .importers.base import NormalizedTransaction


# =============================================================================
# Monarch category to beancount account mapping
# =============================================================================

MONARCH_CATEGORY_MAP = {
    # Income
    "Income": "Income:Salary",
    "Paycheck": "Income:Salary",
    "Interest": "Income:Interest",
    "Dividends": "Income:Dividends",
    "Investment Income": "Income:Investment",
    "Refund": "Income:Refunds",
    # Food
    "Groceries": "Expenses:Food:Groceries",
    "Restaurants": "Expenses:Food:Restaurants",
    "Food & Drink": "Expenses:Food:Other",
    "Coffee Shops": "Expenses:Food:Coffee",
    # Transport
    "Gas": "Expenses:Transport:Gas",
    "Parking": "Expenses:Transport:Parking",
    "Auto Insurance": "Expenses:Transport:Insurance",
    "Auto Payment": "Expenses:Transport:CarPayment",
    "Public Transit": "Expenses:Transport:Transit",
    "Rideshare": "Expenses:Transport:Rideshare",
    "Transportation": "Expenses:Transport:Other",
    # Housing
    "Rent": "Expenses:Housing:Rent",
    "Mortgage": "Expenses:Housing:Mortgage",
    "Utilities": "Expenses:Housing:Utilities",
    "Internet": "Expenses:Housing:Internet",
    "Phone": "Expenses:Housing:Phone",
    "Home Improvement": "Expenses:Housing:Improvement",
    "Home Insurance": "Expenses:Housing:Insurance",
    # Shopping
    "Shopping": "Expenses:Shopping",
    "Clothing": "Expenses:Shopping:Clothing",
    "Electronics": "Expenses:Shopping:Electronics",
    "Amazon": "Expenses:Shopping:Amazon",
    # Entertainment
    "Entertainment": "Expenses:Entertainment",
    "Streaming": "Expenses:Entertainment:Streaming",
    "Movies": "Expenses:Entertainment:Movies",
    "Games": "Expenses:Entertainment:Games",
    # Health
    "Health": "Expenses:Health",
    "Doctor": "Expenses:Health:Doctor",
    "Pharmacy": "Expenses:Health:Pharmacy",
    "Health Insurance": "Expenses:Health:Insurance",
    # Travel
    "Travel": "Expenses:Travel",
    "Hotels": "Expenses:Travel:Hotels",
    "Flights": "Expenses:Travel:Flights",
    # Other
    "Education": "Expenses:Education",
    "Books": "Expenses:Education:Books",
    "Subscriptions": "Expenses:Subscriptions",
    "Gifts": "Expenses:Gifts",
    "Charity": "Expenses:Charity",
    "Fees": "Expenses:Fees",
    "Bank Fee": "Expenses:Fees:Bank",
    "ATM Fee": "Expenses:Fees:ATM",
    "Transfer": "Equity:Transfers",
    "Credit Card Payment": "Liabilities:CreditCard",
}


# Beancount's own ACCOUNT_RE is Unicode-aware, so the slug keeps Unicode
# letters and digits; `\w` covers those but also underscore, which it rejects.
_ACCOUNT_COMPONENT_DISALLOWED = re.compile(r"[^\w-]|_")

# A script with no case of its own still needs an uppercase-or-digit initial.
_UNCASED_INITIAL = "X"


def account_component(name: str) -> str:
    """Slug an arbitrary string into a valid beancount account component.

    A component may hold only letters, digits and dashes and must start with an
    uppercase letter or a digit, so a category like "Internet Services
    (Reimbursed)" has to be stripped before it can go in an account name — an
    invalid one is not rejected at import, it lands in the ledger and breaks the
    parser for every later read.

    Deleting a disallowed character rather than replacing it means two names
    differing only in punctuation collapse together — "Food & Drink" and "Food
    Drink" are both `FoodDrink`. That is inherited from the `replace(" ", "")`
    this replaced, and kept deliberately: substituting a dash instead would give
    every multi-word category a new account name and split its balance across
    the old one and the new at the next sync.

    What is not inherited is a shared fallback for a name with nothing to slug.
    A name in an uncased script gets an initial rather than `Unknown`, since
    merging unrelated categories into one account is a wrong number in a report
    rather than a parse error somebody notices.

    Only a *leading* dash is stripped. Beancount's component class allows a
    trailing one, so removing it would rename an account that already worked.
    """
    slug = _ACCOUNT_COMPONENT_DISALLOWED.sub("", name).lstrip("-")
    if not slug:
        return "Unknown"
    if not (slug[0].isupper() or slug[0].isdigit()):
        slug = slug[0].upper() + slug[1:]
    if not (slug[0].isupper() or slug[0].isdigit()):
        slug = _UNCASED_INITIAL + slug
    return slug


_UNCATEGORIZED_ROOT_BY_KIND = {
    "income": "Income",
    "expense": "Expenses",
    "transfer": "Equity:Transfers",
}


def uncategorized_account(category: str, *, inflow: bool = False, kind: str = "") -> str:
    """The account a category with no mapping posts to.

    Always suffixed, including for an empty category — `account_component`
    slugs that to `Unknown`. A source that gave no category at all posts to the
    bare `Expenses:Uncategorized` (`Income:Uncategorized` for money coming in),
    but that is the callers' own `else` arm, not this function.

    ``kind`` is the source's own word for the category (`income`, `expense`,
    `transfer`; see `source_category_kind`) and decides the root when it is one
    of those, so a refund in an expense category stays an expense. Otherwise
    ``inflow`` does: money coming in goes under Income, so a paycheck no rule
    knows is not an expense.
    """
    root = _UNCATEGORIZED_ROOT_BY_KIND.get(kind) or ("Income" if inflow else "Expenses")
    return f"{root}:Uncategorized:{account_component(category)}"


def source_category_kind(txn) -> str:
    """The source's kind for the transaction's category, or `''` when it gave none.

    Only Monarch gives one: `category.group.type` in the payload kept as
    `raw`. The store keeps the payload in `raw_json` as it was when the row
    was stored or last changed, so a row stored before the query asked for
    the type keeps answering `''` on a rerun. So do any other source, a value
    this code does not know, and Monarch's own `Uncategorized` category,
    whose group type says nothing about which way the money went. `''`
    leaves the sign to decide.
    """
    raw = getattr(txn, "raw", None)
    category = raw.get("category") if isinstance(raw, dict) else None
    if not isinstance(category, dict) or category.get("name") == "Uncategorized":
        return ""
    group = category.get("group")
    kind = group.get("type") if isinstance(group, dict) else None
    return kind if isinstance(kind, str) and kind in _UNCATEGORIZED_ROOT_BY_KIND else ""


def lookup_mapping(
    key: str,
    mapping: dict[str, str],
    fallback: str | Callable[[str], str],
) -> str:
    """Look `key` up in `mapping`: exact match, then case-insensitive, then fall back.

    The one lookup the module's four mapping call sites share. It was written
    out four times — over `MONARCH_CATEGORY_MAP`, over `config.categories`,
    over `config.accounts` and, byte for byte identical to the first, in
    `importers/__init__` — which is what ISSUE-426 collapsed.

    Only the fallback differed between the four, so that is the parameter: a
    plain string where the answer is a configured constant, or a callable where
    it has to be computed from the key. The callable is handed the key with its
    **original case**, since `uncategorized_account` slugs it into an account
    name a lowercased key would spell differently.

    Two orderings are inherited rather than chosen, and both are observable.
    The exact match is tried against the whole mapping first, so an exactly
    spelled key wins over a case variant listed ahead of it; and among case
    variants the walk returns the first in insertion order, which for the
    config maps is the order `config_store` read the rows out in.

    Case folding is `.lower()` rather than `.casefold()`, and nothing is
    Unicode-normalized. Both are inherited, and both reach past this function:
    `core/rules.py` and `config_store`'s rule migration each reproduce this
    lookup and have to answer the same account for the same input, so a change
    here is a change to three things.

    `key.lower()` is computed in the loop body rather than hoisted above it,
    which is deliberate: an empty mapping then never evaluates it, so a caller
    that reaches here with a non-string key gets the fallback rather than an
    `AttributeError`. That is what the four copies did.
    """
    if key in mapping:
        return mapping[key]

    for candidate, value in mapping.items():
        if candidate.lower() == key.lower():
            return value

    if callable(fallback):
        return fallback(key)
    return fallback


def map_monarch_category(category: str) -> str:
    """Map a Monarch category to a beancount account."""
    return lookup_mapping(category, MONARCH_CATEGORY_MAP, uncategorized_account)


def map_monarch_category_with_config(category: str, config: MonarchConfig) -> str:
    """Map a Monarch category, checking config overrides first."""
    return lookup_mapping(category, config.categories, map_monarch_category)


def map_monarch_account(account_name: str, config: MonarchConfig) -> str:
    """Map a Monarch account name to a beancount account."""
    return lookup_mapping(account_name, config.accounts, config.sync.default_account)


# =============================================================================
# The rules engine on the import path
# =============================================================================


def _normalize_monarch_txn(txn: dict) -> NormalizedTransaction | None:
    """One Monarch API payload as a `NormalizedTransaction`.

    The seam the rules engine matches against, and the shape a Fidelity
    transactions source will mirror. Extracted from the inline `txn.get(...)`
    block in `sync_monarch`, so every default here is that block's and not
    `NormalizedTransaction`'s — **`category` in particular**, which defaults to
    `"Uncategorized"` rather than `""`, because that string reaches both the
    narration and the posting account and changing it would move every
    category-less transaction to a different account.

    Returns `None` for a payload whose date will not parse, which is the
    `continue` this replaced: the row is unbookable and the sync drops it.
    """
    from .importers.base import NormalizedTransaction

    txn_date_str = txn.get("date", "") or ""
    try:
        txn_date = datetime.strptime(txn_date_str[:10], "%Y-%m-%d").date()
    except ValueError:
        return None

    merchant = txn.get("merchant", {}).get("name", "") or txn.get("name", "Unknown")
    return NormalizedTransaction(
        date=txn_date,
        amount=float(txn.get("amount", 0)),
        payee=merchant,
        category=txn.get("category", {}).get("name", "") or "Uncategorized",
        account_name=txn.get("account", {}).get("displayName", ""),
        notes=txn.get("notes", "") or "",
        tags=[t.get("name", "") for t in txn.get("tags", [])],
        source_id=txn.get("id", ""),
        raw=txn,
        description=_monarch_description(txn, merchant),
    )


def normalize_monarch_for_store(txn: dict) -> NormalizedTransaction | None:
    """One Monarch payload as the transaction store takes it, or None to drop it.

    `_normalize_monarch_txn` with the account id as `account_name`, so an
    import account keys on an id a rename in Monarch does not change; the
    display name stays in `raw`, which is the payload. A pending row is
    dropped, as `sync_monarch` drops it (ISSUE-160): Monarch replaces it with
    a new id when it settles.
    """
    if txn.get("pending"):
        return None
    row = _normalize_monarch_txn(txn)
    if row is None:
        return None
    row.account_name = str((txn.get("account") or {}).get("id") or "")
    return row


def _monarch_description(txn: dict, merchant: str) -> str:
    """`plaidName` is the statement text the bank sent, the field the GraphQL
    query in `_vendor/monarch_client` asks for; a row without one (manual
    entries) matches `description` conditions on the merchant instead."""
    statement = txn.get("plaidName")
    return statement if isinstance(statement, str) and statement else merchant


@dataclass(frozen=True)
class ImportRulesV2:
    """What one import run classifies and books with, once the v2 rules are in force.

    `rules` are compiled and in scope for the run's source, in `(priority,
    id)` order. `categories` holds every category, archived ones included, so
    a rule naming an archived category still books. `ledger` is the ledger
    this run books into: v2 rules carry no ledger scope, so the ledger skips
    and `book` overrides are read against it at booking time.
    """

    rules: list
    categories: dict
    ledger: str


class Booking(NamedTuple):
    """One transaction's classification, booked into one ledger.

    `posting` and `contra` are None when `skip` is set: the transaction is not
    booked into this ledger, by a skip everywhere or by one naming it.
    """

    skip: bool
    posting: str | None
    contra: str | None
    cls: Any


def _classify_and_book(
    txn: NormalizedTransaction,
    compiled,
    categories,
    ledger: str,
    fallback_contra: str,
) -> Booking:
    """`classify` once, then the ledger skip check, then `book_accounts`.

    The skip check comes first, so a ledger skip counts as filtered and
    `book_accounts` is never asked for a ledger the rules keep the transaction
    out of. That is what makes a migrated v1 ledger-scoped skip book exactly
    as v1 did.
    """
    from . import rules as rule_engine

    cls = rule_engine.classify(txn, compiled)
    if rule_engine.skipped_in(cls, ledger):
        return Booking(True, None, None, cls)
    posting, contra = rule_engine.book_accounts(
        cls, txn, ledger=ledger, categories=categories,
        fallback_contra=fallback_contra,
    )
    return Booking(False, posting, contra, cls)


def missing_category_warning(cls, categories) -> str | None:
    """The run warning for a classification whose category no longer exists.

    A category deleted outside the API leaves a rule pointing at nothing;
    `book_accounts` falls back to the uncategorized account without raising,
    so the result is what tells the user.
    """
    if cls.category_id is None or cls.category_id in categories:
        return None
    rule_id = next(
        (hit.rule_id for hit in cls.hits if hit.slot == "category"), None,
    )
    return f"rule {rule_id} names missing category {cls.category_id}"


def classification_rule_ids(cls, ledger: str) -> list[int]:
    """The rules that filled a slot acting in `ledger`, once each, in evaluation order.

    The classification is ledger-neutral, so a rule whose only effect is in
    another ledger is left out, as v1's `rule_ids` held only its run's scope.
    """
    from .rules import hit_applies_to

    seen: list[int] = []
    for hit in cls.hits:
        if hit.rule_id not in seen and hit_applies_to(hit.slot, ledger):
            seen.append(hit.rule_id)
    return seen


def booked_category_id(cls, ledger: str) -> int | None:
    """The category that booked `ledger`'s posting, or None when a `book`
    override decided it; the coverage card labels the account by this."""
    from .rules import posting_overridden

    if posting_overridden(cls, ledger):
        return None
    return cls.category_id


def dedup_hashes(txn_date: str, amount: float, source_payee: str, booked_payee: str) -> list[str]:
    """The content hashes a transaction may already be in the ledger under.

    The payee as booked comes first: it is what the entry carries, so it is
    what a re-import finds and what gets tracked. The source payee follows
    when a rule renamed it, for an entry booked before the rename rule existed.
    """
    hashes = [compute_transaction_hash(txn_date, abs(amount), booked_payee)]
    if booked_payee != source_payee:
        hashes.append(compute_transaction_hash(txn_date, abs(amount), source_payee))
    return hashes


def load_import_rules(
    db_path,
    ledger: str,
    source: str,
) -> tuple[ImportRulesV2 | list | None, list[int]]:
    """The rules for one import run, and the ids that would not compile.

    Three answers, and the import paths branch on the type: an
    `ImportRulesV2` once the v2 migration has run; a list of compiled v1
    rules while it has not (a failed v2 migration keeps every import on the
    v1 engine); `None` for the dict path, described below.

    One helper for all four loading sites — `sync_all_profiles`' two branches,
    `cli._sync_monarch_ledgers`' two — so the compile and the drop report are
    written once. `db_path` may be `None`, which is a deployment with no money
    DB reachable: the answer is `(None, [])` rather than `([], [])`, since
    those two are opposite instructions to `sync_monarch`. An empty list means
    the store answered and had nothing in scope; `None` means there was no
    store to ask, and today's dict path stands.

    **Call this before the caller's own connection has written anything.**
    `load_rules_for_run` calls `init_db`, which is a write transaction on a
    second connection to the same file, and the sync's `db_conn` holds its
    write lock open until it commits. `config_store._connect` sets no busy
    timeout, so a load issued mid-sync is an immediate `database is locked`
    rather than a wait — see `load_import_rules_for_ledgers`, which is what a
    caller syncing several ledgers in one pass takes for exactly this reason.
    """
    from istota.money import config_store
    from . import rules as rule_engine

    if db_path is None:
        return None, []
    stored = config_store.load_rules_for_run(db_path, ledger, source)
    if stored is None:
        # The store says its table is not authoritative — a migration that did
        # not complete. Passing its seed rows on would run the import against
        # a rule set carrying none of the user's own map while the
        # `MonarchConfig` beside it was still served from the legacy tables.
        return None, []
    # An empty list is v2 or v1 only by the sentinel, so it is asked.
    if (stored and isinstance(stored[0], rule_engine.RuleV2)) or (
        not stored and config_store.rules_v2_migrated(db_path)
    ):
        compiled, dropped = rule_engine.compile_rules_v2_reporting(stored)
        return ImportRulesV2(
            rules=rule_engine.rules_v2_in_scope(compiled, source),
            categories=config_store.load_categories(db_path),
            ledger=ledger,
        ), dropped
    return rule_engine.compile_rules_reporting(stored)


def run_rule_test(db_path, txn: NormalizedTransaction, *, ledger: str, source: str) -> dict:
    """Score a made-up transaction against the rules one import run would use.

    The one loader behind the HTTP rule test, `istota money rules test` and
    the skill's `transaction-rules test`, so all three see exactly the rules
    and categories an import of `source` into `ledger` would. Raises
    `config_store.RulesNotMigratedError` before the v2 migration, when imports
    still run the v1 engine and a v2 answer would describe behaviour this
    deployment does not have.

    The account is matched as the run would see it: once Monarch feeds the
    store, a `monarch-api` row carries the account id, so a display name is
    resolved to it, and `account` in the report says what it was matched as.
    """
    from istota.money import config_store
    from . import rules as rule_engine

    loaded, dropped = load_import_rules(db_path, ledger, source)
    if not isinstance(loaded, ImportRulesV2):
        raise config_store.RulesNotMigratedError()
    given = txn.account_name
    if given:
        txn.account_name = config_store.resolve_rule_account(db_path, source, given)
    report = rule_engine.rule_test_report(
        txn, loaded.rules, categories=loaded.categories, ledger=ledger, dropped=dropped,
    )
    if given:
        report["account"] = {"given": given, "matched_as": txn.account_name}
    return report


# The web editor's live preview reads this many of the newest rows, as a sample.
RULE_PREVIEW_SCAN = 500
RULE_PREVIEW_EXAMPLES = 10


def rule_preview(
    db_path,
    *,
    source: str,
    conditions,
    limit: int = RULE_PREVIEW_EXAMPLES,
    offset: int = 0,
    since: date | None = None,
    sample: bool = False,
    ledgers=(),
) -> dict:
    """How many stored rows an unsaved rule's conditions match, with one page of them.

    The rows are Monarch's synced rows and the transaction store's imported
    rows together, a Monarch row the store holds counted once, as the store's;
    `since` leaves out rows dated before it. By default every row in scope is
    read, so `matched` counts every stored row the conditions match. `sample` reads
    only the newest `RULE_PREVIEW_SCAN` rows, for the rule editor's live
    preview, and says so in the answer.

    `examples` is the page of matches from `offset`, `limit` long (at most
    `intake.MAX_LIST_LIMIT`), newest first in a stable order (date, then each
    table's own newest-first order), beside `total`, `offset` and `limit`.
    Only `source` and `conditions` decide a match, so no actions are taken.
    The one implementation behind the HTTP preview, `istota money rules
    preview` and the skill's `transaction-rules preview`. Raises `ValueError`
    (with a field path) for a bad condition. Reads stored rows and writes
    nothing. An account display name is resolved as saving the rule would
    resolve it (`config_store.resolve_rule_conditions`). A store row's
    `ledger_account` is resolved as an import resolves it, from `ledgers` (the
    user's) and the import accounts (`intake.ledger_accounts_by_key`); a
    legacy synced row has none.
    """
    from istota.money import config_store
    from istota.money import db as money_db
    from . import rules as rule_engine
    from .intake import page_bounds

    limit, offset = page_bounds(limit, offset)
    if isinstance(conditions, list):
        conditions = config_store.resolve_rule_conditions(db_path, source, conditions)
    compiled = rule_engine.compile_conditions(conditions)
    candidate = rule_engine.CompiledRuleV2(
        rule=rule_engine.RuleV2(
            id=0, name="", source=source, priority=rule_engine.DEFAULT_PRIORITY,
            enabled=True, origin="", note="", conditions=compiled, actions=(),
        ),
        conditions=compiled,
    )
    scan = RULE_PREVIEW_SCAN if sample else None
    # `get_db` alone would create an empty file with no tables.
    money_db.init_db(db_path)
    with money_db.get_db(db_path) as conn:
        rows = money_db.get_recent_source_rows(conn, limit=scan, exclude_stored=True)
        rows += money_db.get_recent_imported_rows(conn, limit=scan)
    # A stable sort keeps each table's own newest-first order within a date.
    rows.sort(key=lambda txn: txn.date, reverse=True)
    if since is not None:
        rows = [txn for txn in rows if txn.date >= since]
    if scan is not None:
        rows = rows[:scan]
    from .intake import ledger_accounts_by_key

    ledger_accounts = ledger_accounts_by_key(
        config_store.list_ledger_settings(db_path), list(ledgers),
        config_store.list_import_accounts(db_path),
    )
    for txn in rows:
        if txn.raw.get("stored"):
            txn.ledger_account = ledger_accounts.get((txn.raw.get("source"), txn.account_name), "")
    matched = [
        txn for txn in rows
        if (not source or txn.raw.get("source") == source)
        and rule_engine.matches_v2(candidate, txn)
    ]
    return {
        "matched": len(matched),
        "scanned": len(rows),
        "sample": sample,
        "total": len(matched),
        "offset": offset,
        "limit": limit,
        "examples": [
            {
                "date": txn.date.isoformat(),
                "payee": txn.payee,
                "amount": txn.amount,
                "posted_account": txn.raw.get("posted_account"),
            }
            for txn in matched[offset:offset + limit]
        ],
    }


def rule_coverage(
    db_path, *, field: str = "category", limit: int = 500, profile: str | None = None,
) -> dict:
    """Distinct source values recent imports carried, and what each posted to.

    `profile` None reads every profile; `''` reads the rows a profile-less
    sync wrote. `untraced`, the rows with no source category, is present only
    for `field='category'`, since it says nothing about the account column.
    The one implementation behind the HTTP coverage card, `istota money rules
    coverage` and the skill's `transaction-rules coverage`. Raises
    `ValueError` for an unknown field.
    """
    from istota.money import config_store
    from istota.money import db as money_db
    from .categories import category_label

    # `get_db` alone would create an empty file and no tables, and a money DB
    # from before `_migrate_monarch_synced_columns` has no `profile` column.
    money_db.init_db(db_path)
    with money_db.get_db(db_path) as conn:
        values = money_db.get_source_value_coverage(
            conn, field=field, limit=limit, profile=profile,
        )
        untraced = (
            money_db.get_untraced_synced_count(conn, profile=profile)
            if field == "category"
            else None
        )
    categories = config_store.load_categories(db_path)
    for value in values:
        category = categories.get(value["category_id"])
        value["category_label"] = category_label(category) if category else None
    answer: dict = {"field": field, "values": values}
    if untraced is not None:
        answer["untraced"] = untraced
    return answer


def load_import_rules_for_ledgers(db_path, ledger_names, source: str) -> dict:
    """`load_import_rules` per ledger for a **profile** loop, keyed by name.

    A pre-pass, and the ordering is the whole point rather than an
    optimization: a sync loop writes to `db_conn` as it goes and holds that
    write transaction until it commits, so loading a later ledger's rules
    from inside the loop opens a second connection against a lock it cannot
    wait on. Every ledger's rules are read before the first row is written.

    Deduplicated by name, since two profiles can share a ledger and the scope
    is the ledger.

    **A profile whose ledger is empty gets the dict path, never the global
    scope.** This is `config_store._rule_scope`'s refusal reached by a second
    route, and it has to be repeated because this function derives the scope
    from `MonarchProfile.ledger` rather than asking the store. An empty ledger
    resolves to `''`, which the engine reads as "any" — so that profile would
    be scored against the *global* map while its own `MonarchConfig` was
    served from the legacy tables it still lives in. `upsert_monarch_profile`
    refuses to blank a ledger, but `save_monarch` writes one through
    `_upsert_profile_row` unchecked and a stored row predating that guard is
    never revisited, so the shape is reachable rather than hypothetical.

    Only profile loops call this. The three ledger-less callers — a CSV import
    with no ledger name, and the no-profiles sync branch — are asking for the
    global scope on purpose and take `load_import_rules` directly.
    """
    loaded: dict = {}
    for name in ledger_names:
        if name in loaded:
            continue
        loaded[name] = (None, []) if not name else load_import_rules(
            db_path, name, source,
        )
    return loaded


def load_monarch_cutover(db_path) -> dict[str, str]:
    """The cutover `sync_monarch` takes, or none without a money DB.

    Load it before the sync's own connection writes, for the reason
    `load_import_rules` gives.
    """
    from istota.money import config_store

    if db_path is None:
        return {}
    return config_store.monarch_cutovers(db_path)


def annotate_rule_drops(result: dict, dropped: list[int]) -> dict:
    """Put a compile drop on an import result, in place.

    A dropped rule is not symmetric with the other refusals in this feature:
    dropping a `posting_account` rule lands a transaction in
    `Expenses:Uncategorized`, where it is visible, but dropping a **`skip`**
    imports a transaction the user excluded on purpose. That widens the run
    rather than narrowing it, so it has to reach whoever reads the result and
    not only the log.

    Absent keys on a clean run, so nothing has to learn a zero.
    """
    if dropped:
        result["rule_drop_count"] = len(dropped)
        result["dropped_rule_ids"] = list(dropped)
    return result


def _resolve_with_rules(txn: dict, rules):
    """`(normalized, resolution)` for one Monarch payload, or `None`.

    The v1 engine, kept for the failed-v2-migration fallback only; the v2
    rules go through `_classify_and_book`.

    Called twice per transaction — once in the pre-filter to answer the skip
    question before dedup, once in the entry loop for the accounts. The dedup
    passes between them carry raw API dicts, so caching would mean keying a
    side table on a payload's identity or on an id that can be empty; a second
    ordered pass over a short list is the cheaper thing to be right about.
    """
    from . import rules as rule_engine

    normalized = _normalize_monarch_txn(txn)
    if normalized is None:
        return None
    return normalized, rule_engine.resolve(normalized, rules)


def _accounts_from_resolution(resolution, category: str, config: MonarchConfig):
    """`(posting, contra)` for one resolution, with the unfilled slots filled.

    The fallbacks are exactly what the two mapping functions end on, minus the
    tiers the rule list already carries: the config's own maps are the
    compatibility view of these same rows, and `MONARCH_CATEGORY_MAP` is
    seeded at priority 900. Consulting either again would apply one tier twice.
    """
    contra = (
        resolution.contra_account
        if resolution.contra_account is not None
        else config.sync.default_account
    )
    posting = (
        resolution.posting_account
        if resolution.posting_account is not None
        else uncategorized_account(category)
    )
    return posting, contra


def _reconciled_posting_account(
    current_txn: dict,
    rules,
    category: str,
    config: MonarchConfig,
    stored_account: str,
) -> str:
    """What a *previously synced* transaction resolves to under today's rules.

    Two arms answer with `stored_account`, and both are the conservative
    direction on purpose: the caller books a correcting ledger entry whenever
    this differs from what is stored, so an unanswerable question must read as
    "nothing changed" rather than as a change.

    A payload whose date will not parse cannot be resolved at all. And a
    resolution that comes back `skip` has no posting account to offer, so a
    skip rule added later does not reverse a transaction already booked —
    **except on `field='tag'`, and that exception is the inertness contract
    rather than an oversight.** Reversal is what an exclude tag has always
    done, through `still_has_business_tag`, and after Stage 2
    `config_store._load_tag_filters` builds `MonarchTagFilters.exclude` out of
    the `field='tag', action='skip'` rules themselves — so a tag skip rule
    still reaches that path and still reverses, exactly as the config value it
    replaced did. A `payee` or `category` skip has no such predecessor, and
    making one retroactive would turn a rule edit into a rewrite of the user's
    booked history. So two rules differing only in `field` do differ here, and
    the asymmetry is the shape of what each one is compatible with.

    On v2 the same answer comes from `book_accounts`, and a skip in this
    ledger, of either kind, answers with the stored account as v1's skip did.
    The uncategorized fallback reads the category's group type, which rows
    synced before ISSUE-1286 were booked without; where only that differs,
    the stored account stands, for the same reason a later skip rule does.
    """
    if isinstance(rules, ImportRulesV2):
        normalized = _normalize_monarch_txn(current_txn)
        if normalized is None:
            return stored_account
        booking = _classify_and_book(
            normalized, rules.rules, rules.categories, rules.ledger,
            config.sync.default_account,
        )
        if booking.skip:
            return stored_account
        if booking.posting != stored_account and source_category_kind(normalized):
            untyped = _normalize_monarch_txn(
                {**current_txn, "category": {**current_txn["category"], "group": None}},
            )
            before = _classify_and_book(
                untyped, rules.rules, rules.categories, rules.ledger,
                config.sync.default_account,
            )
            if before.posting == stored_account:
                return stored_account
        return booking.posting
    resolved = _resolve_with_rules(current_txn, rules)
    if resolved is None or resolved[1].skip:
        return stored_account
    return _accounts_from_resolution(resolved[1], category, config)[0]


# =============================================================================
# Tag filtering
# =============================================================================


def parse_tags(tags_str: str) -> list[str]:
    """Parse comma-separated tags from Monarch CSV Tags column."""
    if not tags_str or not tags_str.strip():
        return []
    return [t.strip() for t in tags_str.split(",") if t.strip()]


def filter_by_tags(
    tags: list[str],
    include_tags: list[str] | None,
    exclude_tags: list[str] | None,
) -> bool:
    """Check if transaction passes tag filters.

    Returns True if transaction passes filters.
    """
    if include_tags:
        if not any(t in include_tags for t in tags):
            return False

    if exclude_tags:
        if any(t in exclude_tags for t in tags):
            return False

    return True


# =============================================================================
# TOML/Markdown config parsing
# =============================================================================


def parse_monarch_config(
    config_path: Path,
    secrets: dict | None = None,
) -> MonarchConfig:
    """Parse Monarch Money config file (TOML or MONARCH.md) into MonarchConfig.

    Args:
        config_path: Path to monarch.toml or MONARCH.md
        secrets: Optional dict from secrets file. If present, secrets["monarch"]
                 fields override credentials from the config file.
    """
    from istota.money._config_io import read_toml_config
    data = read_toml_config(config_path)

    monarch = data.get("monarch", {})

    # Merge secrets overlay onto credentials.
    secret_creds = (secrets or {}).get("monarch", {})
    credentials = MonarchCredentials(
        session_id=secret_creds.get("session_id") or monarch.get("session_id"),
        csrftoken=secret_creds.get("csrftoken") or monarch.get("csrftoken"),
    )

    sync_data = monarch.get("sync", {})
    sync = MonarchSyncSettings(
        lookback_days=sync_data.get("lookback_days", 30),
        default_account=sync_data.get("default_account", "Assets:Bank:Checking"),
        recategorize_account=sync_data.get("recategorize_account", "Expenses:Personal-Expense"),
    )

    accounts = monarch.get("accounts", {})
    categories = monarch.get("categories", {})

    tags_data = monarch.get("tags", {})
    tags = MonarchTagFilters(
        include=tags_data.get("include", []),
        exclude=tags_data.get("exclude", []),
    )

    # Parse per-ledger profiles
    profiles = []
    for profile_name, profile_data in monarch.get("profiles", {}).items():
        profile_sync_data = profile_data.get("sync", {})
        profile_sync = MonarchSyncSettings(
            lookback_days=profile_sync_data.get("lookback_days", sync.lookback_days),
            default_account=profile_data.get("default_account", profile_sync_data.get("default_account", sync.default_account)),
            recategorize_account=profile_data.get("recategorize_account", profile_sync_data.get("recategorize_account", sync.recategorize_account)),
        )

        profile_tags_data = profile_data.get("tags", {})
        profile_tags = MonarchTagFilters(
            include=profile_tags_data.get("include", []),
            exclude=profile_tags_data.get("exclude", []),
        )

        # Profile accounts/categories inherit from top-level if not set
        profile_accounts = profile_data.get("accounts", None)
        if profile_accounts is None:
            profile_accounts = dict(accounts)
        profile_categories = profile_data.get("categories", None)
        if profile_categories is None:
            profile_categories = dict(categories)

        profiles.append(MonarchProfile(
            name=profile_name,
            ledger=profile_data.get("ledger", profile_name),
            sync=profile_sync,
            accounts=profile_accounts,
            categories=profile_categories,
            tags=profile_tags,
        ))

    return MonarchConfig(
        credentials=credentials,
        sync=sync,
        accounts=accounts,
        categories=categories,
        tags=tags,
        profiles=profiles,
    )


# =============================================================================
# Beancount formatting
# =============================================================================


def quote_string(value: str) -> str:
    """``value`` as a beancount string literal: backslash, then quote, escaped.

    Escaping only the quote let a payee ending in a backslash escape the
    closing quote and break the file, and dropped the backslash from one in
    the middle (ISSUE-1031).
    """
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def format_beancount_transaction(
    txn_date: date,
    payee: str,
    narration: str,
    posting_account: str,
    contra_account: str,
    amount: float,
    currency: str = "USD",
    metadata: dict[str, str] | None = None,
    tags: Sequence[str] = (),
) -> str:
    """Format a single beancount transaction.

    ``metadata`` renders as indented ``key: "value"`` lines between the
    header and the postings (e.g. ``{"id": ...}`` / ``{"monarch-id": ...}``).
    ``tags`` render after the narration as ``#a #b``. They are `money_tags`
    names, validated as beancount tag names when the rule was saved.
    """
    header = f'{txn_date.isoformat()} * {quote_string(payee)} {quote_string(narration)}'
    if tags:
        header += " " + " ".join(f"#{tag}" for tag in tags)
    lines = [header]

    if metadata:
        for key, value in metadata.items():
            lines.append(f'  {key}: {quote_string(value)}')

    if amount < 0:
        lines.append(f'  {posting_account}  {abs(amount):.2f} {currency}')
        lines.append(f'  {contra_account}')
    else:
        lines.append(f'  {contra_account}  {amount:.2f} {currency}')
        lines.append(f'  {posting_account}')

    return "\n".join(lines)


def format_recategorization_entry(
    txn_date: date,
    merchant: str,
    posted_account: str,
    contra_account: str | None,
    amount: float,
    recategorize_account: str = "Expenses:Personal-Expense",
    currency: str = "USD",
) -> str | None:
    """Format a ledger entry that handles a #business tag being removed in Monarch.

    For income postings, emits a true reversal of the original entry — income
    that was synced as business income is undone entirely. Requires
    `contra_account` from the original entry; returns None when it's missing
    (legacy rows synced before contra_account was tracked) so the caller can
    fall back or surface a warning.

    For expense postings, emits a category swap: the cash leg is untouched,
    only the expense bucket changes from posted_account to
    recategorize_account. ``amount`` is the signed Monarch amount, so a
    refund moves back the way it was booked (ISSUE-1029).
    """
    if posted_account.startswith("Income:"):
        if not contra_account:
            return None
        return format_beancount_transaction(
            txn_date=txn_date,
            payee=merchant,
            narration=BUSINESS_INCOME_REVERSAL_NARRATION,
            posting_account=posted_account,
            contra_account=contra_account,
            amount=-amount,
            metadata={"id": new_txn_id()},
        )

    lines = [f'{txn_date.isoformat()} * {quote_string(merchant)} {quote_string(BUSINESS_TAG_REMOVED_NARRATION)}']
    lines.append(f'  id: "{new_txn_id()}"')
    lines.extend(_move_legs(posted_account, recategorize_account, amount, currency))
    return "\n".join(lines)


def format_category_change_entry(
    txn_date: date,
    merchant: str,
    old_account: str,
    new_account: str,
    amount: float,
    currency: str = "USD",
) -> str:
    """Format a ledger entry that moves a transaction from one category to another.

    The cash leg is untouched; only the category account changes. ``amount``
    is the signed Monarch amount, so a charge comes out as `DR new / CR old`
    and a refund or an income credit as `DR old / CR new` (ISSUE-1029).
    """
    lines = [f'{txn_date.isoformat()} * {quote_string(merchant)} {quote_string(CATEGORY_CHANGE_NARRATION)}']
    lines.append(f'  id: "{new_txn_id()}"')
    lines.extend(_move_legs(old_account, new_account, amount, currency))
    return "\n".join(lines)


def _move_legs(
    old_account: str, new_account: str, amount: float, currency: str,
) -> list[str]:
    """Postings that move a synced amount from ``old_account`` to ``new_account``.

    ``format_beancount_transaction`` books ``-amount`` to the category
    account whatever the sign, so undoing it there is ``+amount`` and
    rebooking it to the new account is ``-amount``.
    """
    return [
        f'  {old_account}  {amount:.2f} {currency}',
        f'  {new_account}  {-amount:.2f} {currency}',
    ]


# =============================================================================
# Ledger file operations
# =============================================================================


def _read_ledger_bytes(ledger_path: Path) -> bytes | None:
    """The ledger's bytes, None when there is no file, refusing anything else.

    The ledger tree is in the user's workspace, which their tasks write, so a
    link at the ledger's name would otherwise be read into a backup inside the
    tree (ISSUE-723).
    """
    try:
        fd = os.open(ledger_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError(errno.EINVAL, "ledger is not a regular file", str(ledger_path))
        return fh.read()


def write_import_file(ledger_path: Path, name: str, text: str) -> Path:
    """Write ``imports/<ledger stem>/<name>`` beside the ledger, no link followed.

    Every ledger shares one ``imports/`` folder, and dedup reads the staging
    copies as ledger content, so each ledger's copies go in a folder of its
    own: another ledger's copy of a transaction both book is not a booking
    here (ISSUE-1282).
    """
    from istota.workspace.writes import open_or_create_dirs  # noqa: PLC0415

    fd = open_or_create_dirs(ledger_path.parent, ["imports", ledger_path.stem])
    try:
        replace_at(fd, name, text.encode("utf-8"))
    finally:
        os.close(fd)
    return ledger_path.parent / "imports" / ledger_path.stem / name


_ENTRY_ID_RE = re.compile(r'^[ \t]+id:[ \t]*"([^"\n]+)"', re.MULTILINE)


def _read_entry_ids(dir_fd: int, name: str) -> set[str] | None:
    from istota.sandbox.confined import open_regular_at  # noqa: PLC0415

    fd = open_regular_at(dir_fd, name)
    if fd is None:
        return None
    with os.fdopen(fd, "rb") as fh:
        return set(_ENTRY_ID_RE.findall(fh.read().decode("utf-8", "replace")))


def adopt_loose_audit_copies(ledgers_dir: Path) -> int:
    """Move each loose ``imports/*.beancount`` into its ledger's folder.

    Before ISSUE-1282 every ledger's audit copies sat loose in the shared
    ``imports/``, and dedup still reads a loose copy for every ledger, so a
    household copy kept the business ledger skipping a transaction both
    book. An audit copy carries the ``id:`` of each entry it copies, which
    names its ledger: a copy whose ids are all in exactly one ledger moves
    to ``imports/<stem>/``. One with no ids, or ids in no ledger or in two,
    stays loose. Returns how many moved; every failure leaves the file where
    it was.
    """
    from istota.sandbox.confined import open_dir, open_or_create_dirs  # noqa: PLC0415

    imports_fd = open_dir(ledgers_dir, "imports")
    if imports_fd is None:
        return 0
    try:
        loose: dict[str, set[str]] = {}
        with os.scandir(imports_fd) as it:
            for entry in it:
                if entry.name.endswith(".beancount") and entry.is_file(follow_symlinks=False):
                    try:
                        ids = _read_entry_ids(imports_fd, entry.name)
                    except OSError:
                        continue
                    if ids:
                        loose[entry.name] = ids
        if not loose:
            return 0

        ledger_ids: dict[str, set[str]] = {}
        ledgers_fd = open_dir(ledgers_dir)
        if ledgers_fd is None:
            return 0
        try:
            with os.scandir(ledgers_fd) as it:
                for entry in it:
                    if entry.name.endswith(".beancount") and entry.is_file(follow_symlinks=False):
                        ids = _read_entry_ids(ledgers_fd, entry.name)
                        if ids:
                            ledger_ids[entry.name[: -len(".beancount")]] = ids
        finally:
            os.close(ledgers_fd)

        moved = 0
        for name, ids in sorted(loose.items()):
            owners = [stem for stem, held in ledger_ids.items() if ids <= held]
            if len(owners) != 1:
                continue
            try:
                dest_fd = open_or_create_dirs(ledgers_dir, ["imports", owners[0]])
            except (OSError, ValueError):
                continue
            try:
                os.stat(name, dir_fd=dest_fd, follow_symlinks=False)
            except FileNotFoundError:
                try:
                    os.rename(name, name, src_dir_fd=imports_fd, dst_dir_fd=dest_fd)
                    moved += 1
                except OSError:
                    pass
            except OSError:
                pass
            finally:
                os.close(dest_fd)
        if moved:
            logging.getLogger(__name__).info("money: moved %d audit copies into ledger folders", moved)
        return moved
    finally:
        os.close(imports_fd)


def write_audit_copy(ledger_path: Path, name: str, text: str, result: dict, key: str) -> None:
    """The audit copy of entries already booked, written after the append.

    Best effort: the rows are in the ledger and tracked by now, so a failed
    copy is reported on ``result`` rather than raised, which would skip the
    run's invoice matching and every later profile (ISSUE-1030).
    """
    try:
        result[key] = str(write_import_file(ledger_path, name, text))
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).warning(
            "money: audit copy %s not written: %s", name, type(exc).__name__,
        )
        result.setdefault("staging_errors", []).append(name)


def backup_ledger(ledger_path: Path, max_backups: int = 10) -> Path | None:
    """Create a timestamped backup of the ledger file before modification.

    ``backups/`` is opened from the ledger's directory without following a
    link, and the copy, the pruning and the publish all go through that
    descriptor (ISSUE-723). Not shutil's copy: its xattr step raises EIO on
    some FUSE workspace mounts (#694), and a failed backup blocks the ledger
    write behind it.
    """
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"{ledger_path.name}.{timestamp}"
    copy = save_ledger_copy(ledger_path, name)
    if copy is None:
        return None
    from istota.workspace.writes import open_or_create_dirs  # noqa: PLC0415

    fd = open_or_create_dirs(ledger_path.parent, ["backups"])
    try:
        prefix = f"{ledger_path.name}."
        existing = sorted(
            (n for n in os.listdir(fd) if n.startswith(prefix)), reverse=True,
        )
        for old_backup in existing[max_backups:]:
            try:
                if not stat.S_ISDIR(os.stat(old_backup, dir_fd=fd, follow_symlinks=False).st_mode):
                    os.unlink(old_backup, dir_fd=fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(fd)

    return copy


def save_ledger_copy(ledger_path: Path, name: str, *, keep_existing: bool = False) -> Path | None:
    """A copy of the ledger as `backups/<name>`, None when there is no ledger.

    The same no-follow descriptor walk as `backup_ledger`, which prunes only
    names starting with the ledger's file name, so a copy named otherwise
    is kept. With `keep_existing`, a copy already under that name is left as
    it is.
    """
    data = _read_ledger_bytes(ledger_path)
    if data is None:
        return None
    mode = stat.S_IMODE(os.stat(ledger_path, follow_symlinks=False).st_mode)
    from istota.workspace.writes import open_or_create_dirs  # noqa: PLC0415

    fd = open_or_create_dirs(ledger_path.parent, ["backups"])
    try:
        exists = True
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            exists = False
        if not (exists and keep_existing):
            replace_at(fd, name, data, mode=mode)
    finally:
        os.close(fd)
    return ledger_path.parent / "backups" / name


def _append_entries_unlocked(ledger_path: Path, entries: list[str]) -> None:
    """Backup + append entries to the main ledger. Caller must hold the lock.

    Split out so a caller that already holds ``_ledger_lock``
    (``append_to_ledger_checked``, which keeps the lock through a post-write
    bean-check) can append without
    re-acquiring it — the flock is not reentrant across separate open file
    descriptions, so a nested ``_ledger_lock`` would deadlock.
    """
    if not entries:
        return
    backup_ledger(ledger_path)
    # `O_NOFOLLOW` and `S_ISREG`: a link or a FIFO at the ledger's name is
    # refused rather than appended through (ISSUE-723).
    fd = os.open(
        ledger_path,
        os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o644,
    )
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError(errno.EINVAL, "ledger is not a regular file", str(ledger_path))
        for entry in entries:
            f.write(f"\n{entry}\n")


def append_to_ledger(
    ledger_path: Path, entries: list[str], *, open_accounts: Sequence[str] = (),
) -> list[str]:
    """Append beancount entries to the main ledger file with backup.

    Held under the ledger lock so a Monarch sync append can't interleave with
    a concurrent web edit (ISSUE-104). Import is function-local to avoid the
    ``edit`` <-> ``transactions`` module import cycle.

    ``open_accounts`` are the accounts the entries post to. Any the ledger
    has not opened gets an ``open`` directive prepended to the batch, read and
    written under the same lock, so a concurrent edit cannot open one in
    between and leave it opened twice. Returns the accounts opened. An
    unreadable ledger raises before anything is appended.
    """
    if not entries:
        return []
    from .edit import _ledger_lock, restore_snapshots
    from .ledger import ensure_accounts_open

    with _ledger_lock(ledger_path):
        opens = ensure_accounts_open(ledger_path, open_accounts) if open_accounts else []
        # An append that fails partway would leave some entries booked and
        # none tracked, or a truncated entry; put the file back instead.
        snapshots = {ledger_path: _read_ledger_bytes(ledger_path)}
        try:
            _append_entries_unlocked(ledger_path, opens + entries)
        except BaseException:
            restore_snapshots(snapshots)
            raise
    # Each directive is `<date> open <account>`, and an account has no space.
    return [directive.rsplit(" ", 1)[1] for directive in opens]


# A posting line in an entry this module formatted: two spaces, then an
# account. Metadata keys are lowercase, so `  id: "..."` never matches.
_POSTING_ACCOUNT_RE = re.compile(r"^  ([A-Z][^\s:]*(?::[^\s:]+)+)", re.MULTILINE)


def posting_accounts(entries: Sequence[str]) -> list[str]:
    """The accounts the entries post to, once each, in order of first use.

    Read off entries this module formatted (new imports and the sync's two
    correction kinds), which is what `append_to_ledger` opens on demand.
    """
    seen: list[str] = []
    for entry in entries:
        for account in _POSTING_ACCOUNT_RE.findall(entry):
            if account not in seen:
                seen.append(account)
    return seen


def append_to_ledger_checked(
    ledger_path: Path, entries: list[str],
) -> tuple[bool, list[str]]:
    """Append ``entries`` and ``bean-check`` the ledger, or leave it as it was.

    One lock across the snapshot, the append and the check, so the check sees
    no other writer's change and the restore cannot undo one. On a failed or
    unrunnable check the file is put back byte for byte by
    :func:`edit.check_or_restore`, the step the edit and the id backfill use.
    Returns ``(ok, errors)``.
    """
    from .edit import _ledger_lock, check_or_restore, restore_snapshots

    with _ledger_lock(ledger_path):
        snapshots = {ledger_path: _read_ledger_bytes(ledger_path)}
        try:
            _append_entries_unlocked(ledger_path, entries)
        except BaseException:
            restore_snapshots(snapshots)
            raise
        return check_or_restore(ledger_path, snapshots)


# =============================================================================
# CSV import — delegates to core.importers
# =============================================================================


def parse_monarch_csv(
    file_path: Path,
    include_tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
) -> list[dict]:
    """Parse a Monarch Money CSV export.

    Backward-compatible wrapper: returns list[dict] (not NormalizedTransaction).
    """
    from .importers.monarch_csv import parse_monarch_csv as _parse

    normalized = _parse(file_path, include_tags, exclude_tags)
    return [
        {
            "date": txn.date,
            "merchant": txn.payee,
            "category": txn.category,
            "account_name": txn.account_name,
            "original_statement": txn.raw.get("original_statement", ""),
            "amount": txn.amount,
            "notes": txn.notes,
            "tags": txn.tags,
            "owner": txn.raw.get("owner", ""),
        }
        for txn in normalized
    ]


def import_csv(
    ledger_path: Path,
    file_path: Path,
    account: str,
    db_conn=None,
    include_tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
    db_path=None,
    ledger_name: str = "",
) -> dict:
    """Import transactions from Monarch Money CSV export.

    Delegates to the modular import pipeline via core.importers.

    ``db_path`` is what turns the rules engine on, and ``ledger_name`` is the
    ledger the ledger skips and ``book`` overrides are read against — the
    pipeline needs a ledger *name*, and ``ledger_path`` is a file. An empty
    name is not an error: an unnamed ledger gets every rule's effects for all
    ledgers and nothing ledger-specific.

    Without ``db_path`` the shipped ``MONARCH_CATEGORY_MAP`` is still passed as
    the map, which is what a caller with no money DB gets and is the reason the
    constant is a non-goal to retire.
    """
    from .importers import import_transactions
    from .importers.monarch_csv import parse_monarch_csv as _parse

    if not file_path.exists():
        return {"status": "error", "error": f"File not found: {file_path}"}

    try:
        transactions = _parse(file_path, include_tags, exclude_tags)
    except Exception as e:
        return {"status": "error", "error": f"Failed to parse CSV: {e}"}

    if not transactions:
        filter_msg = ""
        if include_tags or exclude_tags:
            filter_msg = " (after applying tag filters)"
        return {"status": "error", "error": f"No valid transactions found in CSV{filter_msg}"}

    rules, dropped = load_import_rules(db_path, ledger_name, "monarch-csv")

    return annotate_rule_drops(
        import_transactions(
            ledger_path=ledger_path,
            transactions=transactions,
            source_name="monarch-csv",
            contra_account=account,
            category_map=MONARCH_CATEGORY_MAP,
            db_conn=db_conn,
            source_file=file_path.name,
            rules=rules,
        ),
        dropped,
    )


# =============================================================================
# Monarch API sync
# =============================================================================


async def fetch_monarch_transactions(
    config: MonarchConfig,
    lookback_days: int,
) -> list[dict]:
    """Fetch transactions from Monarch Money API."""
    from .importers.monarch_api import fetch_monarch_transactions as _fetch
    return await _fetch(config, lookback_days)


async def fetch_transactions_by_ids(
    config: MonarchConfig,
    transaction_ids: list[str],
) -> dict[str, dict]:
    """Fetch specific transactions from Monarch by ID."""
    from .importers.monarch_api import fetch_transactions_by_ids as _fetch
    return await _fetch(config, transaction_ids)


def _ledger_has_posting(ledger_path: Path, synced_txn, expected_account: str) -> bool:
    """Check whether the ledger still contains a transaction matching
    ``synced_txn`` that posts to ``expected_account``.

    Used by the reconciliation loop to detect when the DB tracking record
    is stale relative to the actual ledger state — e.g. because a human
    or the bot edited the original posting directly. Without this check
    the next sync would generate a phantom category-change entry that
    "corrects" something already correct, double-counting the change.

    Match is by (date, payee), and by payee alone for the sync's own
    corrections, which carry the date they were written. When multiple transactions share the same
    date and payee, we return True if any of them still posts to the
    expected account — preferring a false positive (emit the change) over
    a false negative (silently swallow a legitimate change).

    Conservative fallback: if the ledger file is missing, unreadable or not
    decodable, or the synced record is missing date/merchant, return True so
    the original behavior holds and we don't suppress legitimate changes. The
    decode case is caught explicitly because ``UnicodeDecodeError`` is a
    ``ValueError`` rather than an ``OSError``, and the only caller runs inside
    the sync loop with no handler of its own.
    """
    if not ledger_path.exists():
        return True
    if not synced_txn.txn_date or not synced_txn.merchant:
        return True

    try:
        text = ledger_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return True

    target_date = synced_txn.txn_date
    target_merchant = synced_txn.merchant.strip()

    for m in LEDGER_HEADER_RE.finditer(text):
        # A correction is dated the day the sync wrote it, and is where a
        # moved transaction's current account is booked (ISSUE-1065).
        if m.group(1) != target_date and not is_sync_correction(text, m.end()):
            continue
        if target_merchant not in {p.strip() for p in payee_spellings(m.group(2))}:
            continue
        # Posting block runs until the next blank line or next transaction,
        # counted from past the narration, which can hold a blank line itself.
        body = text[narration_end(text, m.end()):].split("\n\n", 1)[0]
        for line in body.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(";"):
                continue
            # Posting lines start with the account name (followed by amount).
            if stripped.startswith(expected_account + " ") or stripped == expected_account:
                return True

    return False


def _load_ledger_monarch_index(ledger_path: Path) -> dict[str, dict]:
    """Map ``monarch-id`` → ``{edited, posted_account}`` for ledger entries.

    Used by the sync reconciler to (a) skip auto-recategorizing entries the
    user edited by hand — those carrying an ``edited:`` metadata line — and
    (b) read the entry's current category account so the DB can be reconciled
    to the manual choice. Matching by the stamped ``monarch-id`` is exact,
    unlike the ``(date, payee)`` text scan in ``_ledger_has_posting``.
    """
    if not ledger_path.exists():
        return {}
    try:
        from beancount.core.data import Transaction

        from .bean_guard import load_ledger

        entries, _errors, _ = load_ledger(ledger_path)
    except Exception:
        return {}

    index: dict[str, dict] = {}
    for e in entries:
        if not isinstance(e, Transaction):
            continue
        mid = e.meta.get("monarch-id")
        if not mid:
            continue
        posted = None
        for p in e.postings:
            if p.account.startswith(("Expenses:", "Income:")):
                posted = p.account
                break
        index[mid] = {"edited": bool(e.meta.get("edited")), "posted_account": posted}
    return index


def _unclaimed_ledger_matches(
    db_conn, content_hash: str, ledger_count: int, profile: str, fetched_ids,
) -> int:
    """Ledger entries with this content that no other Monarch charge accounts for.

    The content hash is for one transaction arriving from two sources. Two
    real charges alike in date, amount and merchant have two Monarch ids, so
    an entry tracked to another id Monarch still returns is not a match for
    a new one; skipping on the hash alone lost the second charge whenever it
    settled in a later sync than the first (ISSUE-1034). A tracked id that
    Monarch no longer returns frees its entry, so a transaction Monarch has
    re-created under a new id is not booked twice. A file import's tracked
    hash stands for one entry even after the ledger copy was edited away.
    """
    if db_conn is None:
        return ledger_count
    from istota.money.db import (
        is_csv_content_hash_imported,
        monarch_synced_ids_by_content_hash,
    )

    tracked_ids = monarch_synced_ids_by_content_hash(db_conn, content_hash, profile)
    still_charged = sum(1 for txn_id in tracked_ids if txn_id in fetched_ids)
    unclaimed = max(ledger_count - still_charged, 0)
    if is_csv_content_hash_imported(db_conn, content_hash):
        unclaimed = max(unclaimed, 1)
    return unclaimed


def _track_monarch_sync(db_conn, profile, synced_data, recategorized_ids, category_change_updates):
    from istota.money.db import (
        mark_monarch_transaction_recategorized,
        track_monarch_transactions_batch,
        update_monarch_transaction_posted_account,
    )

    if synced_data:
        track_monarch_transactions_batch(db_conn, synced_data, profile=profile)
    for txn_id in recategorized_ids:
        mark_monarch_transaction_recategorized(db_conn, txn_id, profile=profile)
    for update in category_change_updates:
        update_monarch_transaction_posted_account(
            db_conn,
            update["monarch_transaction_id"],
            update["posted_account"],
            profile=profile,
        )


def sync_monarch(
    ledger_path: Path,
    config: MonarchConfig,
    db_conn=None,
    dry_run: bool = False,
    transactions: list[dict] | None = None,
    profile: str = "",
    rules=None,
    cutover: dict[str, str] | None = None,
) -> dict:
    """Sync transactions from Monarch Money API and reconcile tag changes.

    Args:
        ledger_path: Path to ledger file
        config: Monarch configuration
        db_conn: Optional database connection for dedup tracking
        dry_run: If True, preview without writing files or tracking
        transactions: Pre-fetched transactions list. If None, fetches from API.
        profile: Profile name for DB tracking (empty string for no profile).
        rules: Compiled transaction rules in evaluation order, or ``None``.
        cutover: Monarch account display name -> ISO start date of the import
            account that replaced it (`config_store.monarch_cutovers`).

    A row on a cut-over account dated on or after its start date is not
    booked or tracked, and is counted in ``cutover_skipped``: the file import
    books that account from then on. Reconciliation of rows already synced is
    unchanged.

    ``rules=None`` is the compatibility contract, and it is not the same as
    ``rules=[]``. ``None`` means *no rule store was consulted*, and the
    function then takes the dict path exactly as it did before this feature
    existed — ``map_monarch_account`` and ``map_monarch_category_with_config``,
    the config's own exclude tags in the pre-filter, no ``rule_ids`` written.
    Every direct caller and every test that predates the rules engine passes
    nothing and gets byte-identical ledger entries. ``[]`` means the store
    *was* asked and had nothing in scope, so the dict tiers no longer apply and
    both slots fall back — which on a migrated deployment cannot happen, since
    the seed alone fills the list.

    An ``ImportRulesV2`` runs the v2 engine (`_classify_and_book`): renamed
    payees, rule notes as the narration, category accounts, ``#tags``, and the
    classification recorded in ``category_id`` and ``tags_out``. A list runs
    v1's ``resolve``, which is what a failed v2 migration leaves in force.
    """
    import asyncio

    # Fetch transactions from API if not pre-fetched
    if transactions is None:
        try:
            transactions = asyncio.run(fetch_monarch_transactions(
                config, config.sync.lookback_days,
            ))
        except Exception as e:
            return {"status": "error", "error": f"Failed to fetch transactions: {e}"}

    # Build lookup of all fetched transactions by ID for reconciliation
    all_txn_by_id = {txn.get("id"): txn for txn in transactions if txn.get("id")}

    # Filter out pending transactions and by tags if configured.
    #
    # ISSUE-160: Monarch doesn't mutate a pending row in place when it
    # settles — it drops the pending transaction and creates a fresh one
    # with a new id and the final (post-tip) amount. Since our dedup keys
    # on monarch-id and a content hash of date+amount+merchant, the pending
    # and settled twins both look new, and the pending copy is left stale in
    # the ledger once its settled sibling lands in a later sync. Skipping
    # pending rows at the source means the ghost is never booked; the settled
    # row becomes the only entry that ever lands (1–3 day settle lag is
    # acceptable for a reconciliation-first ledger).
    #
    # The include gate runs ahead of the rules pass and stays a config read
    # either way: include semantics are a gate over the whole set — *if any
    # include tags are configured, the row must carry one* — which no
    # per-row rule can express. Exclusion is the half that moves: with rules
    # in hand it is a `skip` rule, counted, rather than a silent drop here.
    v2 = rules if isinstance(rules, ImportRulesV2) else None
    pending_skipped_count = 0
    rule_skipped_count = 0
    cutover_skipped = 0
    # Each kept row with its v2 booking, or None on the v1 and dict paths.
    filtered_transactions: list[tuple[dict, Booking | None]] = []
    for txn in transactions:
        if txn.get("pending"):
            pending_skipped_count += 1
            continue
        if cutover:
            account_name = (txn.get("account") or {}).get("displayName") or ""
            starts_on = cutover.get(account_name)
            # ISO dates compare as strings; an empty date never skips here
            # and is dropped later as unparseable.
            if starts_on is not None and (txn.get("date") or "")[:10] >= starts_on:
                cutover_skipped += 1
                continue
        txn_tags = [t.get("name", "") for t in txn.get("tags", [])]
        if not filter_by_tags(
            txn_tags,
            config.tags.include if config.tags.include else None,
            None if rules is not None else (
                config.tags.exclude if config.tags.exclude else None
            ),
        ):
            continue
        booking = None
        if v2 is not None:
            # Before dedup, as on v1. A skip in this ledger counts as filtered.
            normalized = _normalize_monarch_txn(txn)
            if normalized is not None:
                booking = _classify_and_book(
                    normalized, v2.rules, v2.categories, v2.ledger,
                    config.sync.default_account,
                )
                if booking.skip:
                    rule_skipped_count += 1
                    continue
        elif rules is not None:
            # Before dedup, so a skipped transaction is neither booked nor
            # tracked — and so removing a skip rule later re-imports it.
            resolved = _resolve_with_rules(txn, rules)
            if resolved is not None and resolved[1].skip:
                rule_skipped_count += 1
                continue
        filtered_transactions.append((txn, booking))

    # Deduplicate against previously synced transactions and ledger content
    new_transactions = []
    skipped_count = 0
    content_skipped_count = 0

    if not dry_run:
        adopt_loose_audit_copies(ledger_path.parent)
    ledger_counts = ledger_transaction_counts(ledger_path)
    # Per content hash, the ledger matches still free to absorb a Monarch id
    # this sync has not seen. Each skip spends one, so of two alike charges
    # meeting one CSV-booked entry, one is skipped and the other books.
    unclaimed: dict[str, int] = {}

    if db_conn is not None:
        from istota.money.db import (
            is_monarch_transaction_synced,
            get_active_monarch_synced_transactions,
        )

    for txn, booking in filtered_transactions:
        txn_id = txn.get("id", "")
        if (
            db_conn is not None and txn_id
            and is_monarch_transaction_synced(db_conn, txn_id, profile=profile)
        ):
            skipped_count += 1
            continue

        merchant = txn.get("merchant", {}).get("name", "") or txn.get("name", "Unknown")
        booked_payee = (
            booking.cls.payee if booking is not None and booking.cls.payee else merchant
        )
        amount = float(txn.get("amount", 0))
        txn_date_str = txn.get("date", "")[:10]

        matched = None
        for content_hash in dedup_hashes(txn_date_str, amount, merchant, booked_payee):
            if content_hash not in unclaimed:
                unclaimed[content_hash] = _unclaimed_ledger_matches(
                    db_conn, content_hash, ledger_counts[content_hash], profile,
                    all_txn_by_id,
                )
            if unclaimed[content_hash] > 0:
                matched = content_hash
                break
        if matched is not None:
            unclaimed[matched] -= 1
            content_skipped_count += 1
            continue

        new_transactions.append((txn, booking))

    # Build beancount entries for new transactions
    entries = []
    synced_data = []
    # ISSUE-083: what this run actually booked, in ledger sign convention
    # (positive = money in). The invoice matcher reads this rather than
    # re-parsing the staging file to find the new credits.
    imported: list[dict] = []

    warnings: list[str] = []

    for txn, booking in new_transactions:
        txn_date_str = txn.get("date", "")
        try:
            txn_date = datetime.strptime(txn_date_str[:10], "%Y-%m-%d").date()
        except ValueError:
            continue

        merchant = txn.get("merchant", {}).get("name", "") or txn.get("name", "Unknown")
        category = txn.get("category", {}).get("name", "") or "Uncategorized"
        account_name = txn.get("account", {}).get("displayName", "") or ""
        amount = float(txn.get("amount", 0))
        notes = txn.get("notes", "") or ""
        txn_id = txn.get("id", "")
        txn_tags = [t.get("name", "") for t in txn.get("tags", [])]

        rule_ids = None
        payee = merchant
        narration = notes or category
        tags: tuple[str, ...] = ()
        category_id = None
        tags_out = None
        if booking is not None:
            cls = booking.cls
            posting_account, contra_account = booking.posting, booking.contra
            payee = cls.payee or merchant
            narration = cls.notes or narration
            tags = cls.tags
            category_id = booked_category_id(cls, v2.ledger)
            tags_out = json.dumps(list(cls.tags))
            rule_ids = json.dumps(classification_rule_ids(cls, v2.ledger))
            warning = missing_category_warning(cls, v2.categories)
            if warning and warning not in warnings:
                warnings.append(warning)
        elif rules is None:
            contra_account = map_monarch_account(account_name, config)
            posting_account = map_monarch_category_with_config(category, config)
        else:
            resolution = _resolve_with_rules(txn, rules)[1]
            posting_account, contra_account = _accounts_from_resolution(
                resolution, category, config,
            )
            rule_ids = json.dumps([hit.rule_id for hit in resolution.hits])

        entry_metadata = {"id": new_txn_id()}
        if txn_id:
            entry_metadata["monarch-id"] = txn_id

        entry = format_beancount_transaction(
            txn_date=txn_date,
            payee=payee,
            narration=narration,
            posting_account=posting_account,
            contra_account=contra_account,
            amount=amount,
            metadata=entry_metadata,
            tags=tags,
        )
        entries.append(entry)
        imported.append({
            "date": txn_date.isoformat(),
            "amount": amount,
            "payee": payee,
            "account": contra_account,
            "income_account": posting_account,
            "ledger_txn_id": entry_metadata["id"],
            "monarch_id": txn_id,
        })

        if txn_id:
            synced_data.append({
                "id": txn_id,
                "tags_json": json.dumps(txn_tags),
                "amount": amount,
                # The payee as booked: the reconciliation finds the entry by
                # it and writes its corrections under it.
                "merchant": payee,
                "posted_account": posting_account,
                "contra_account": contra_account,
                "txn_date": txn_date.isoformat(),
                "content_hash": compute_transaction_hash(txn_date.isoformat(), abs(amount), payee),
                # What the mapping consumed, so the coverage surface needn't
                # read a category back out of a slugged account name.
                # `rule_ids` stays NULL where no engine ran — `None` and `[]`
                # are different facts, and the card renders them differently.
                "src_category": category,
                "src_account": account_name,
                "src_source": "monarch-api",
                "src_payee": merchant,
                "src_description": _monarch_description(txn, merchant),
                "rule_ids": rule_ids,
                "category_id": category_id,
                "tags_out": tags_out,
            })

    # Reconciliation: check for tag/category changes on previously synced transactions
    recategorized_entries = []
    recategorized_ids = []
    recat_skipped_legacy: list[str] = []
    category_change_entries = []
    category_change_updates = []
    phantom_skipped: list[str] = []  # ISSUE-071: stale DB tracking, ledger already updated
    edited_respected: list[str] = []  # entries the user edited by hand — left alone

    if db_conn is not None:
        active_synced = get_active_monarch_synced_transactions(db_conn, profile=profile)

        # Index ledger entries by monarch-id so we can honor manual edits.
        ledger_monarch_index = (
            _load_ledger_monarch_index(ledger_path) if active_synced else {}
        )

        def respect_manual_edit(synced_txn) -> bool:
            """Skip an entry carrying ``edited:``, reconciling the DB to the
            account it posts to now rather than the one it was moved from."""
            ledger_entry = ledger_monarch_index.get(synced_txn.monarch_transaction_id)
            if not (ledger_entry and ledger_entry["edited"]):
                return False
            edited_respected.append(synced_txn.monarch_transaction_id)
            actual = ledger_entry["posted_account"]
            if actual and actual != synced_txn.posted_account:
                category_change_updates.append({
                    "monarch_transaction_id": synced_txn.monarch_transaction_id,
                    "posted_account": actual,
                })
            return True

        if active_synced:
            for synced_txn in active_synced:
                current_txn = all_txn_by_id.get(synced_txn.monarch_transaction_id)
                if current_txn is None:
                    continue

                current_tags = [t.get("name", "") for t in current_txn.get("tags", [])]
                still_has_business_tag = filter_by_tags(
                    current_tags,
                    config.tags.include if config.tags.include else None,
                    config.tags.exclude if config.tags.exclude else None,
                )

                if not still_has_business_tag:
                    if (
                        synced_txn.amount is not None
                        and synced_txn.posted_account
                        and synced_txn.merchant
                        and synced_txn.txn_date
                        and not respect_manual_edit(synced_txn)
                    ):
                        recat_entry = format_recategorization_entry(
                            txn_date=date.today(),
                            merchant=synced_txn.merchant,
                            posted_account=synced_txn.posted_account,
                            contra_account=synced_txn.contra_account,
                            amount=synced_txn.amount,
                            recategorize_account=config.sync.recategorize_account,
                        )
                        if recat_entry is None:
                            recat_skipped_legacy.append(synced_txn.monarch_transaction_id)
                        else:
                            recategorized_entries.append(recat_entry)
                            recategorized_ids.append(synced_txn.monarch_transaction_id)
                    continue

                if (
                    synced_txn.amount is not None
                    and synced_txn.posted_account
                    and synced_txn.merchant
                    and synced_txn.txn_date
                ):
                    current_category = current_txn.get("category", {}).get("name", "") or "Uncategorized"
                    if rules is None:
                        new_posted_account = map_monarch_category_with_config(
                            current_category, config,
                        )
                    else:
                        # The same answer the ingest loop would give, or the
                        # stored account. Recomputing through the dict path
                        # while the ingest ran on rules makes the two disagree
                        # on any rule the compatibility view cannot express —
                        # a `contains`, a `payee` match — and the disagreement
                        # is not silent: it books a category-change entry on
                        # every sync, for ever, double-counting the move.
                        new_posted_account = _reconciled_posting_account(
                            current_txn, rules, current_category, config,
                            synced_txn.posted_account,
                        )

                    if new_posted_account != synced_txn.posted_account:
                        if respect_manual_edit(synced_txn):
                            continue

                        # ISSUE-071: the DB tracking record may be stale if a
                        # human or the bot edited the original posting in the
                        # ledger directly. If the ledger no longer contains
                        # the OLD account, the change was already made
                        # out-of-band — skip the entry to avoid double-counting,
                        # but still update the DB so future syncs see reality.
                        if not _ledger_has_posting(
                            ledger_path, synced_txn, synced_txn.posted_account,
                        ):
                            phantom_skipped.append(synced_txn.monarch_transaction_id)
                            category_change_updates.append({
                                "monarch_transaction_id": synced_txn.monarch_transaction_id,
                                "posted_account": new_posted_account,
                            })
                            continue

                        cat_entry = format_category_change_entry(
                            txn_date=date.today(),
                            merchant=synced_txn.merchant,
                            old_account=synced_txn.posted_account,
                            new_account=new_posted_account,
                            amount=synced_txn.amount,
                        )
                        category_change_entries.append(cat_entry)
                        category_change_updates.append({
                            "monarch_transaction_id": synced_txn.monarch_transaction_id,
                            "posted_account": new_posted_account,
                        })

    # Prepare result
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    result = {
        "status": "ok",
        "transaction_count": len(entries),
        "skipped_count": skipped_count,
        "content_skipped_count": content_skipped_count,
        "pending_skipped_count": pending_skipped_count,
        "cutover_skipped": cutover_skipped,
        "recategorized_count": len(recategorized_entries),
        "recat_skipped_legacy_count": len(recat_skipped_legacy),
        "category_changed_count": len(category_change_entries),
        "edited_respected_count": len(edited_respected),
        "dry_run": dry_run,
        "imported": imported,
    }
    if rules is not None:
        # Absent rather than zero on the dict path, so a caller can tell "no
        # engine ran" from "the engine ran and skipped nothing".
        result["rule_skipped_count"] = rule_skipped_count
    if warnings:
        result["warnings"] = warnings
    if edited_respected:
        result["edited_respected_ids"] = edited_respected
    if recat_skipped_legacy:
        result["recat_skipped_legacy_ids"] = recat_skipped_legacy
    if phantom_skipped:
        result["phantom_change_skipped_count"] = len(phantom_skipped)
        result["phantom_change_skipped_ids"] = phantom_skipped

    if dry_run:
        result["message"] = f"Would import {len(entries)} transactions"
        if entries:
            result["sample_entries"] = entries[:3]
        if recategorized_entries:
            result["sample_recategorizations"] = recategorized_entries[:3]
        if category_change_entries:
            result["sample_category_changes"] = category_change_entries[:3]
        return result

    # Staging files go after the append, for the reason import_transactions
    # gives: dedup reads them as ledger (ISSUE-1030).
    batch = entries + recategorized_entries + category_change_entries
    # The rows are recorded first, under a savepoint the append's failure rolls
    # back: recorded after it, a refused insert left entries no row tracked,
    # and the caller commits what was written before the failure.
    if db_conn is not None:
        db_conn.execute("SAVEPOINT monarch_sync_profile")
    try:
        if db_conn is not None:
            _track_monarch_sync(
                db_conn, profile, synced_data, recategorized_ids, category_change_updates,
            )
        opened = append_to_ledger(ledger_path, batch, open_accounts=posting_accounts(batch))
    except BaseException:
        if db_conn is not None:
            db_conn.execute("ROLLBACK TO monarch_sync_profile")
            db_conn.execute("RELEASE monarch_sync_profile")
        raise
    if db_conn is not None:
        db_conn.execute("RELEASE monarch_sync_profile")
    if opened:
        result["accounts_opened"] = opened

    # Write new transactions to staging file
    if entries:
        header = f"; Synced from Monarch Money API on {datetime.now().isoformat()}\n"
        header += f"; Lookback days: {config.sync.lookback_days}\n"
        header += f"; Transaction count: {len(entries)}\n"
        if skipped_count > 0:
            header += f"; Skipped (already synced): {skipped_count}\n"
        if content_skipped_count > 0:
            header += f"; Skipped (already in ledger): {content_skipped_count}\n"
        header += "; Auto-appended to main ledger. Staging file kept for audit trail.\n\n"
        write_audit_copy(
            ledger_path, f"monarch_sync_{timestamp}.beancount",
            header + "\n\n".join(entries) + "\n", result, "staging_file",
        )

    # Write recategorizations to separate staging file
    if recategorized_entries:
        header = f"; Recategorizations from Monarch Money on {datetime.now().isoformat()}\n"
        header += "; These transactions had their business tag removed in Monarch\n"
        header += f"; Recategorization count: {len(recategorized_entries)}\n"
        header += f"; Target account: {config.sync.recategorize_account}\n"
        header += "; Auto-appended to main ledger. Staging file kept for audit trail.\n\n"
        write_audit_copy(
            ledger_path, f"monarch_recategorize_{timestamp}.beancount",
            header + "\n\n".join(recategorized_entries) + "\n", result, "recategorize_file",
        )

    # Write category changes to separate staging file
    if category_change_entries:
        header = f"; Category changes from Monarch Money on {datetime.now().isoformat()}\n"
        header += "; These transactions were recategorized in Monarch\n"
        header += f"; Category change count: {len(category_change_entries)}\n"
        header += "; Auto-appended to main ledger. Staging file kept for audit trail.\n\n"
        write_audit_copy(
            ledger_path, f"monarch_category_change_{timestamp}.beancount",
            header + "\n\n".join(category_change_entries) + "\n", result, "category_change_file",
        )

    # Build message
    messages = []
    if entries:
        messages.append(f"Synced {len(entries)} new transactions")
    if recategorized_entries:
        messages.append(f"Created {len(recategorized_entries)} recategorization entries")
    if recat_skipped_legacy:
        messages.append(
            f"Skipped {len(recat_skipped_legacy)} income recat(s) — legacy rows "
            "missing contra_account; reverse manually"
        )
    if category_change_entries:
        messages.append(f"Updated {len(category_change_entries)} categories")
    if edited_respected:
        messages.append(
            f"Left {len(edited_respected)} hand-edited transaction(s) as edited"
        )
    if not entries and not recategorized_entries and not category_change_entries:
        messages.append("No changes")
    if pending_skipped_count:
        messages.append(
            f"Skipped {pending_skipped_count} pending (not yet settled)"
        )
    if cutover_skipped:
        messages.append(
            f"Skipped {cutover_skipped} on accounts now imported from a file"
        )

    result["message"] = ". ".join(messages)
    return result


def sync_all_profiles(
    config: MonarchConfig,
    ledgers: list[dict],
    db_conn=None,
    dry_run: bool = False,
    db_path=None,
) -> dict:
    """Sync Monarch transactions across all configured profiles.

    If no profiles are defined, falls back to syncing with the first ledger
    using the flat config (backward compatible).

    Fetches transactions from Monarch once and passes them to each profile's sync.

    ``db_path`` is what turns the rules engine on. Rules are scoped by ledger,
    so they are loaded once per profile — not once per run — and both branches
    below load their own: the no-profiles branch is the only way a deployment
    without profiles syncs at all, and dropping it would leave that shape on
    the dict path for good. ``None`` leaves every branch on the dict path,
    which is what a direct caller and every pre-existing test get.
    """
    import asyncio

    if not config.profiles:
        # Backward compatible: no profiles, sync to default ledger
        if not ledgers:
            return {"status": "error", "error": "No ledgers configured"}
        rules, dropped = load_import_rules(
            db_path, ledgers[0].get("name", ""), "monarch-api",
        )
        result = annotate_rule_drops(
            sync_monarch(
                ledgers[0]["path"], config, db_conn=db_conn, dry_run=dry_run,
                rules=rules, cutover=load_monarch_cutover(db_path),
            ),
            dropped,
        )

        result["ledger"] = ledgers[0]["name"]
        return result

    # Fetch transactions once for all profiles
    lookback = max(p.sync.lookback_days for p in config.profiles)
    try:
        all_transactions = asyncio.run(fetch_monarch_transactions(config, lookback))
    except Exception as e:
        return {"status": "error", "error": f"Failed to fetch transactions: {e}"}

    # Build ledger lookup
    ledger_by_name = {entry["name"].lower(): entry for entry in ledgers}

    # Ahead of the loop, not inside it: the loop writes through `db_conn` and
    # holds that write transaction, so a load from inside it opens a second
    # connection against a lock it cannot wait on.
    rules_by_ledger = load_import_rules_for_ledgers(
        db_path, [p.ledger for p in config.profiles], "monarch-api",
    )
    cutover = load_monarch_cutover(db_path)  # ahead of the loop, as the rules are

    profile_results = []
    for profile in config.profiles:
        ledger_entry = ledger_by_name.get(profile.ledger.lower())
        if ledger_entry is None:
            profile_results.append({
                "name": profile.name,
                "ledger": profile.ledger,
                "status": "error",
                "error": f"Ledger '{profile.ledger}' not found",
            })
            continue

        # Build a profile-scoped config with the profile's settings
        # but sharing credentials from the top-level config
        profile_config = MonarchConfig(
            credentials=config.credentials,
            sync=profile.sync,
            accounts=profile.accounts,
            categories=profile.categories,
            tags=profile.tags,
        )

        rules, dropped = rules_by_ledger[profile.ledger]
        result = annotate_rule_drops(
            sync_monarch(
                ledger_entry["path"], profile_config,
                db_conn=db_conn, dry_run=dry_run,
                transactions=all_transactions,
                profile=profile.name,
                rules=rules,
                cutover=cutover,
            ),
            dropped,
        )
        result["name"] = profile.name
        result["ledger"] = ledger_entry["name"]
        profile_results.append(result)

    return {"status": "ok", "profiles": profile_results}


# =============================================================================
# Add transaction
# =============================================================================


def add_transaction(
    ledger_path: Path,
    txn_date: date,
    payee: str,
    narration: str,
    debit: str,
    credit: str,
    amount: float | str | Decimal,
    currency: str = "USD",
) -> dict:
    """Add a transaction to the ledger, or leave the ledger as it was.

    The amount is rounded to cents once, half up, and the rounded figure is
    both what is booked and what is reported (ISSUE-1035). Through ``str``,
    so a float is read as the digits it prints as: ``2.675`` is 2.68, where
    formatting the binary value gave 2.67.
    """
    try:
        value = Decimal(str(amount))
        # NaN quantizes to NaN and then raises on the comparison below.
        if not value.is_finite():
            raise InvalidOperation
        booked = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return {"status": "error", "error": f"Invalid amount: {amount!r}"}
    if booked <= 0:
        return {
            "status": "error",
            "error": f"Amount must be positive: {amount!r} books as {booked}",
        }

    txn = f'{txn_date} * {quote_string(payee)} {quote_string(narration)}\n'
    txn += f'  id: "{new_txn_id()}"\n'
    txn += f'  {debit}  {booked} {currency}\n'
    txn += f'  {credit}\n'

    # Appended to the main ledger, the file bean-check validates: a
    # transactions/ subdir no ledger include()s let the check pass vacuously
    # (ISSUE-158). Rolled back on a failed check, so an invalid entry cannot
    # stay behind and refuse every later edit (ISSUE-1031).
    success, errors = append_to_ledger_checked(ledger_path, [txn])
    if not success:
        return {
            "status": "error",
            "error": "Ledger validation failed; transaction not added",
            "validation_errors": errors[:5],
            "file": str(ledger_path),
        }

    return {
        "status": "ok",
        "date": txn_date.isoformat(),
        "payee": payee,
        "amount": float(booked),
        "currency": currency,
        "debit": debit,
        "credit": credit,
        "file": str(ledger_path),
    }
