"""Renaming a ledger account in the ledger and in every store that names it (ISSUE-1287).

An account name lives in the ledger and in a dozen columns of ``money.db``:
import accounts, routes, categories, rules, Monarch profiles and settings and
their synced rows, the store's bookings and classifications, invoicing. A
rename that reaches the ledger and not a column books new rows to an account
the ledger no longer opens, or stops a stored row matching its entry and
books it again.

`rename_account` does both halves as one change. It takes the import lock,
opens one write transaction, and holds each ledger's lock while it rewrites
every file of the ledger's include tree and ``bean-check``s the result; the
database commits only after every check passes, and a failed check restores
the files and rolls the database back. ``OLD`` renames its subaccounts too.

Scope: a column keyed by ledger is renamed for the ledgers being renamed and
no other. A ledger-neutral value (a category's default account, a rule's
book action with no ledger, the Monarch fallbacks, invoicing) applies to
every ledger, so renaming it while another ledger's files still use ``OLD``
would move that ledger too: the rename is refused then, unless
``all_ledgers`` renames every ledger that uses ``OLD`` at once. Tax account
patterns are regular expressions and are reported, never rewritten.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

from istota.lib.timestamps import iso_now
from istota.money import config_store, db
from istota.money.core.bean_guard import is_refusal, load_ledger
from istota.money.core.dedup import QUOTED_STRING
from istota.money.core.edit import (
    LedgerLocked,
    _atomic_write,
    _ledger_lock,
    _split_lines,
    restore_snapshots,
)
from istota.money.core.intake import _now as _store_now
from istota.money.core.intake import household_ledger
from istota.money.core.rules import conditions_key
from istota.money.core.ledger import run_bean_check
from istota.money.core.transactions import _read_ledger_bytes, backup_ledger
from istota.money.intake_ops import ImportBusy, import_lock


class RenameRefused(ValueError):
    """The rename was refused before anything was written."""


def renamed_account(value, old: str, new: str) -> str | None:
    """``value`` under ``new`` if it is ``old`` or one of its subaccounts, else None."""
    if not isinstance(value, str):
        return None
    if value == old:
        return new
    if value.startswith(old + ":"):
        return new + value[len(old):]
    return None


# Characters that cannot be part of an account name, so they may border one.
_BORDER = r"""\s()\[\]{},"';@"""


def rename_in_text(text: str, old: str, new: str) -> tuple[str, int]:
    """Rename ``old`` and its subaccounts in beancount text; return it and the count.

    Strings, `;` comments and org-mode heading lines are left as they are, so
    a payee or a note that mentions the account keeps its words. An account
    that only starts with ``old`` (``Assets:BankOld``, ``Assets:Bank-2``) is
    not touched.
    """
    pattern = re.compile(
        rf"(?P<skip>{QUOTED_STRING}|;[^\n]*|^\*[^\n]*)"
        rf"|(?<![^{_BORDER}]){re.escape(old)}(?=:|[{_BORDER}]|$)",
        re.DOTALL | re.MULTILINE,
    )
    count = 0

    def replace(match: re.Match) -> str:
        nonlocal count
        if match.group("skip") is not None:
            return match.group(0)
        count += 1
        return new

    return pattern.sub(replace, text), count


def _renamed_postings(text, old: str, new: str) -> str | None:
    """A split booking's `postings_json`, `[{account, amount}]`, renamed; None
    when no posting names ``old``. Two postings a merge folds onto one account
    stay two, as the ledger text holds them; the next pass writes them merged."""
    try:
        postings = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None
    if not isinstance(postings, list):
        return None
    touched = False
    for posting in postings:
        if not isinstance(posting, dict):
            continue
        value = renamed_account(posting.get("account"), old, new)
        if value is not None:
            posting["account"] = value
            touched = True
    return json.dumps(postings) if touched else None


# Columns holding JSON rather than one account name, each with its rewriter.
_JSON_COLUMNS = {("money_bookings", "postings_json"): _renamed_postings}

_PROFILES_OF_LEDGER = "SELECT id FROM monarch_profiles WHERE lower(ledger) = :ledger"

# (table, columns, scope, neutral). A scoped row runs once per renamed ledger,
# with `:ledger` lowercased; a neutral one runs once and applies to every ledger.
_COLUMNS: tuple[tuple[str, tuple[str, ...], str, bool], ...] = (
    ("import_account_ledgers", ("account",), "lower(ledger) = :ledger", False),
    ("category_ledger_accounts", ("account",), "lower(ledger) = :ledger", False),
    ("ledger_routes", ("default_contra",), "lower(ledger) = :ledger", False),
    (
        "money_bookings", ("posting_account", "contra_account", "postings_json"),
        "lower(ledger) = :ledger", False,
    ),
    ("invoice_payment_matches", ("account", "income_account"), "lower(ledger) = :ledger", False),
    (
        "monarch_profiles", ("default_account", "recategorize_account"),
        "lower(ledger) = :ledger", False,
    ),
    ("monarch_account_map", ("beancount_account",), f"profile_id IN ({_PROFILES_OF_LEDGER})", False),
    ("monarch_category_map", ("beancount_account",), f"profile_id IN ({_PROFILES_OF_LEDGER})", False),
    # A route adopting a deleted profile still reads that profile's rows.
    (
        "monarch_synced_transactions", ("posted_account", "contra_account"),
        "profile IN (SELECT name FROM monarch_profiles WHERE lower(ledger) = :ledger"
        " UNION SELECT adopts_profile FROM ledger_routes"
        " WHERE lower(ledger) = :ledger AND adopts_profile != '')",
        False,
    ),
    (
        "transaction_rules", ("target",),
        "action IN ('posting_account', 'contra_account') AND ledger != '' AND lower(ledger) = :ledger",
        False,
    ),
    (
        "transaction_rules", ("target",),
        "action IN ('posting_account', 'contra_account') AND ledger = ''", True,
    ),
    ("money_categories", ("account",), "1", True),
    # Profile 0 holds the maps a profile with none of its own falls back to.
    (
        "monarch_account_map", ("beancount_account",),
        f"profile_id = {config_store.GLOBAL_PROFILE_ID}", True,
    ),
    (
        "monarch_category_map", ("beancount_account",),
        f"profile_id = {config_store.GLOBAL_PROFILE_ID}", True,
    ),
    (
        "invoicing_companies",
        ("ar_account", "bank_account", "payment_detection_income_account"), "1", True,
    ),
    ("invoicing_clients", ("ar_account",), "1", True),
    ("invoicing_services", ("income_account",), "1", True),
)

# The intake's tables stamp in its own format; the config store's in ISO.
_STORE_TABLES = frozenset({"money_bookings", "money_transactions"})


def _stamp(table: str) -> str:
    return _store_now() if table in _STORE_TABLES else iso_now()


def _has_updated_at(conn: sqlite3.Connection, table: str) -> bool:
    return any(row[1] == "updated_at" for row in conn.execute(f"PRAGMA table_info({table})"))


def _rename_columns(conn, table, columns, scope, ledger, old, new) -> int:
    stamped = _has_updated_at(conn, table)
    rows = conn.execute(
        f"SELECT rowid AS _rowid, {', '.join(columns)} FROM {table} WHERE {scope}",
        {"ledger": ledger},
    ).fetchall()
    changed = 0
    for row in rows:
        sets = {}
        for column in columns:
            rename = _JSON_COLUMNS.get((table, column), renamed_account)
            value = rename(row[column], old, new)
            if value is not None:
                sets[column] = value
        if not sets:
            continue
        if stamped:
            sets["updated_at"] = _stamp(table)
        conn.execute(
            f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in sets)} WHERE rowid = ?",
            (*sets.values(), row["_rowid"]),
        )
        changed += 1
    return changed


def _rename_book_json(conn, ledgers, old, new) -> tuple[int, int]:
    """A row's own booked accounts, `{ledger or '': {slot: account}}`.

    Returns the rows changed and how many of them changed under the `''`
    key, which books in every ledger.
    """
    changed = neutral = 0
    for row in conn.execute("SELECT id, book_json FROM money_transactions WHERE book_json != '{}'"):
        book = json.loads(row["book_json"] or "{}")
        touched = set()
        for key, slots in book.items():
            if not isinstance(slots, dict):
                continue
            if key != "" and key.lower() not in ledgers:
                continue
            for slot, account in slots.items():
                value = renamed_account(account, old, new)
                if value is not None:
                    slots[slot] = value
                    touched.add(key)
        if touched:
            conn.execute(
                "UPDATE money_transactions SET book_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(book), _store_now(), row["id"]),
            )
            changed += 1
            neutral += "" in touched
    return changed, neutral


def _rename_rule_actions(conn, ledgers, old, new) -> tuple[int, int]:
    """Rules v2 book actions with no ledger or a renamed one; counted as above."""
    changed = neutral = 0
    for row in conn.execute("SELECT id, actions_json FROM transaction_rules_v2"):
        actions = json.loads(row["actions_json"] or "[]")
        touched = set()
        for action in actions:
            if not isinstance(action, dict) or action.get("type") != "book":
                continue
            ledger = str(action.get("ledger") or "").lower()
            if ledger not in ledgers and ledger != "":
                continue
            value = renamed_account(action.get("account"), old, new)
            if value is not None:
                action["account"] = value
                touched.add(ledger)
        if touched:
            conn.execute(
                "UPDATE transaction_rules_v2 SET actions_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(actions), iso_now(), row["id"]),
            )
            changed += 1
            neutral += "" in touched
    return changed, neutral


# A `ledger_account` condition names an account in the household ledger, or
# with `starts_with` a prefix of one; `contains` matches a fragment and is left.
_LEDGER_ACCOUNT_OPS = ("exact", "iexact", "starts_with")


def _rename_rule_conditions(conn, old, new) -> int:
    """Rules v2 `ledger_account` conditions naming `old` or under it."""
    changed = 0
    for row in conn.execute("SELECT id, conditions_json FROM transaction_rules_v2"):
        conditions = json.loads(row["conditions_json"] or "[]")
        touched = False
        for condition in conditions:
            if not isinstance(condition, dict) or condition.get("field") != "ledger_account":
                continue
            if condition.get("op") not in _LEDGER_ACCOUNT_OPS:
                continue
            value = condition.get("value")
            if condition.get("op") == "iexact" and isinstance(value, str):
                # Matched case-blind, so renamed case-blind; written in the new spelling.
                value = renamed_account(value.casefold(), old.casefold(), new)
            else:
                value = renamed_account(value, old, new)
            if value is not None:
                condition["value"] = value
                touched = True
        if touched:
            conn.execute(
                "UPDATE transaction_rules_v2 SET conditions_json = ?, conditions_key = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(conditions), conditions_key(conditions), iso_now(), row["id"]),
            )
            changed += 1
    return changed


def _rename_income_lines(conn, old, new) -> int:
    """An invoice's `{income account: amount}`, which its payment posts.

    A merge can fold two keys into one, so amounts under one name are summed.
    """
    changed = 0
    for row in conn.execute("SELECT number, income_lines FROM invoices WHERE income_lines != '{}'"):
        lines = json.loads(row["income_lines"] or "{}")
        if not any(renamed_account(account, old, new) for account in lines):
            continue
        merged: dict[str, float] = {}
        for account, amount in lines.items():
            key = renamed_account(account, old, new) or account
            merged[key] = round(merged.get(key, 0) + amount, 2)
        conn.execute(
            "UPDATE invoices SET income_lines = ? WHERE number = ?",
            (json.dumps(merged), row["number"]),
        )
        changed += 1
    return changed


def _rename_settings(conn, table, keys, old, new) -> int:
    """Account values in a JSON key/value settings table."""
    changed = 0
    for key in keys:
        row = conn.execute(f"SELECT value FROM {table} WHERE key = ?", (key,)).fetchone()
        if row is None:
            continue
        value = renamed_account(json.loads(row["value"]), old, new)
        if value is not None:
            config_store._kv_set(conn, table, key, value)
            changed += 1
    return changed


def _rename_rows(
    conn, ledgers: list[str], old, new, household: str | None = None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Rename in every store; return the rows changed per table, and the neutral ones.

    `household` is the ledger that takes everything: a `ledger_account`
    condition reads that ledger alone, so it is renamed only with it.
    """
    rows: Counter[str] = Counter()
    neutral: Counter[str] = Counter()
    for table, columns, scope, is_neutral in _COLUMNS:
        if is_neutral:
            count = _rename_columns(conn, table, columns, scope, "", old, new)
            rows[table] += count
            neutral[table] += count
            continue
        for ledger in ledgers:
            rows[table] += _rename_columns(conn, table, columns, scope, ledger, old, new)
    for table, rename in (
        ("money_transactions", _rename_book_json),
        ("transaction_rules_v2", _rename_rule_actions),
    ):
        changed, neutral_changed = rename(conn, set(ledgers), old, new)
        rows[table] += changed
        neutral[table] += neutral_changed
    if household is not None and household in ledgers:
        rows["transaction_rules_v2"] += _rename_rule_conditions(conn, old, new)
    for table, count in (
        ("invoices", _rename_income_lines(conn, old, new)),
        ("invoicing_settings", _rename_settings(
            conn, "invoicing_settings", ("default_ar_account", "default_bank_account"), old, new,
        )),
        ("monarch_settings", _rename_settings(
            conn, "monarch_settings", ("sync.default_account", "sync.recategorize_account"), old, new,
        )),
    ):
        rows[table] += count
        neutral[table] += count
    return (
        {table: count for table, count in sorted(rows.items()) if count},
        {table: count for table, count in sorted(neutral.items()) if count},
    )


def _tax_patterns_matching(conn, old, new, renamed: list[str]) -> list[str]:
    """Tax patterns that match ``old`` and not ``new``: the estimate loses the account.

    The patterns count only in the tax ledger (ISSUE-1296), so a rename in any
    other ledger loses the estimate nothing.
    """
    row = conn.execute(
        "SELECT ledger FROM ledger_routes WHERE tax_ledger = 1 AND archived_at IS NULL",
    ).fetchone()
    if row is None or row["ledger"] not in renamed:
        return []
    out = []
    for row in conn.execute("SELECT kind, pattern FROM tax_account_patterns ORDER BY kind, pattern"):
        try:
            compiled = re.compile(f"^(?:{row['pattern']})", re.IGNORECASE)
        except re.error:
            continue
        if compiled.match(old) and not compiled.match(new):
            out.append(f"{row['kind']}: {row['pattern']}")
    return out


def _check_names(old: str, new: str) -> None:
    for name in (old, new):
        if not config_store._is_account(name):
            raise RenameRefused(f"{name!r} is not a beancount account name")
    if old == new:
        raise RenameRefused("the old and new names are the same")
    if old.split(":", 1)[0] != new.split(":", 1)[0]:
        raise RenameRefused("a rename keeps the account's root (Assets, Liabilities, …)")
    if new.startswith(old + ":"):
        raise RenameRefused(f"{new} is under {old}, which the rename moves too")


def _ledger_accounts(path: Path) -> tuple[list, list, dict, set[str]]:
    from beancount.core import getters

    entries, errors, options = load_ledger(path)
    return entries, errors, options, set(getters.get_accounts(entries))


def _uses(accounts: set[str], old: str) -> bool:
    return any(account == old or account.startswith(old + ":") for account in accounts)


def _merge_drops(entries, mapping: dict[str, str]) -> dict[Path, set[int]]:
    """The `open` and `close` lines a merge leaves duplicated, 0-based per file.

    The earliest `open` is kept. The merged account is open as long as any
    account folded into it is, so a `close` is kept only when every one of
    them was closed, and then only the latest. Anything else that no longer
    adds up (currencies, balance assertions) is `bean-check`'s to refuse.
    """
    from beancount.core.data import Close, Open

    targets = set(mapping.values())
    opens: dict[str, list] = {}
    closes: dict[str, list] = {}
    for entry in entries:
        if isinstance(entry, (Open, Close)):
            final = mapping.get(entry.account, entry.account)
            if final in targets:
                found = opens if isinstance(entry, Open) else closes
                found.setdefault(final, []).append(entry)
    dropped: list = []
    for target, found in opens.items():
        if len(found) < 2:
            continue
        # The entry already named `new` wins a tie.
        found.sort(key=lambda e: (e.date, e.account in mapping))
        dropped += found[1:]
        target_closes = sorted(closes.get(target, []), key=lambda e: (e.date, e.account not in mapping))
        if len(target_closes) == len(found):
            dropped += target_closes[:-1]
        else:
            dropped += target_closes
    drops: dict[Path, set[int]] = {}
    for entry in dropped:
        drops.setdefault(Path(entry.meta["filename"]), set()).add(int(entry.meta["lineno"]) - 1)
    return drops


def _drop_lines(text: str, indexes: set[int]) -> str:
    """Remove each directive line and the indented metadata under it."""
    lines = _split_lines(text)
    for index in sorted(indexes, reverse=True):
        end = index + 1
        while end < len(lines) and lines[end][:1] in (" ", "\t") and lines[end].strip():
            end += 1
        del lines[index:end]
    return "".join(lines)


def rename_account(
    db_path: Path | str,
    ledgers: list[dict],
    ledger_name: str,
    old: str,
    new: str,
    *,
    merge: bool = False,
    all_ledgers: bool = False,
    dry_run: bool = False,
) -> dict:
    """Rename ``old`` to ``new`` in a ledger and in every store, or change nothing.

    ``ledgers`` is the user's ledger list (``name``, ``path``). With
    ``all_ledgers`` every other ledger whose files use ``old`` is renamed in
    the same change.
    """
    try:
        _check_names(old, new)
    except RenameRefused as exc:
        return {"status": "error", "error": str(exc)}
    target = next((e for e in ledgers if e["name"].lower() == ledger_name.lower()), None)
    if target is None:
        return {"status": "error", "error": f"Ledger '{ledger_name}' not found"}

    others = []
    for entry in ledgers:
        if entry is not target and _uses(_ledger_accounts(Path(entry["path"]))[3], old):
            others.append(entry)
    targets = [target, *others] if all_ledgers else [target]
    also_in = [] if all_ledgers else [entry["name"] for entry in others]

    config_store.init_db(db_path)
    db.init_db(db_path)
    household = household_ledger(config_store.list_ledger_settings(db_path), ledgers)
    try:
        with import_lock(db_path), db.get_db(db_path) as conn, ExitStack() as locks:
            conn.execute("BEGIN IMMEDIATE")
            for entry in sorted(targets, key=lambda e: str(e["path"])):
                locks.enter_context(_ledger_lock(Path(entry["path"])))
            return _rename_locked(
                conn, targets, old, new, merge=merge, dry_run=dry_run, also_in=also_in,
                household=household,
            )
    except (ImportBusy, LedgerLocked) as exc:
        return {"status": "error", "error": str(exc) or "a ledger is locked by another writer"}


def _refuse(conn, error: str, **detail) -> dict:
    conn.rollback()
    return {"status": "error", "error": error, **detail}


def _rename_locked(conn, targets, old, new, *, merge, dry_run, also_in, household=None) -> dict:
    snapshots: dict[Path, bytes | None] = {}
    new_texts: dict[Path, str] = {}
    accounts_renamed: dict[str, dict[str, str]] = {}
    merged: dict[str, list[str]] = {}
    occurrences = 0
    for target in targets:
        name = target["name"]
        entries, errors, options, accounts = _ledger_accounts(Path(target["path"]))
        if any(is_refusal(error) for error in errors):
            return _refuse(conn, f"Ledger '{name}' could not be read")
        if errors:
            return _refuse(
                conn, f"Ledger '{name}' has errors; fix them before renaming",
                validation_errors=[str(error.message) for error in errors[:10]],
            )
        mapping = {a: renamed_account(a, old, new) for a in accounts if renamed_account(a, old, new)}
        taken = sorted(account for account in mapping.values() if account in accounts)
        if taken and not merge:
            return _refuse(
                conn,
                f"{', '.join(taken)} already in ledger '{name}'; pass --merge to merge into it",
            )
        drops = _merge_drops(entries, mapping) if merge else {}
        for filename in options.get("include", []):
            path = Path(filename)
            data = _read_ledger_bytes(path)
            if data is None:
                continue
            original = data.decode("utf-8")
            text = _drop_lines(original, drops[path]) if path in drops else original
            text, count = rename_in_text(text, old, new)
            occurrences += count
            if text != original:
                snapshots[path] = data
                new_texts[path] = text
        accounts_renamed[name] = dict(sorted(mapping.items()))
        if taken:
            merged[name] = taken

    rows, neutral = _rename_rows(
        conn, [t["name"].lower() for t in targets], old, new, household=household,
    )
    if neutral and also_in:
        return _refuse(
            conn,
            f"{', '.join(also_in)} also use {old}, and {', '.join(neutral)} apply to every"
            " ledger; pass --all-ledgers to rename it there too",
            also_in_ledgers=also_in,
        )
    result = {
        "status": "ok",
        "dry_run": dry_run,
        "ledgers": [t["name"] for t in targets],
        "old": old,
        "new": new,
        "accounts": accounts_renamed,
        "merged": merged,
        "ledger_occurrences": occurrences,
        "files": sorted(str(path) for path in new_texts),
        "rows": rows,
        "also_in_ledgers": also_in,
        "tax_patterns": _tax_patterns_matching(
            conn, old, new, [t["name"].lower() for t in targets],
        ),
    }
    if dry_run:
        conn.rollback()
        return result

    try:
        for path, text in new_texts.items():
            backup_ledger(path)
            _atomic_write(path, text)
        for target in targets:
            ok, errors = run_bean_check(Path(target["path"]))
            if not ok:
                restore_snapshots(snapshots)
                return _refuse(
                    conn,
                    f"The rename left ledger '{target['name']}' invalid; nothing was changed",
                    validation_errors=errors[:10],
                )
        conn.commit()
    except BaseException:
        restore_snapshots(snapshots)
        raise
    return result
