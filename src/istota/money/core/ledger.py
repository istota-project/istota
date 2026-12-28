"""Beancount ledger operations: validation, queries, reports, lots, wash sales."""

from __future__ import annotations

import ast
import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from .ledger_reader import LedgerReader, bean_argv, bean_env, parse_query_csv, read_ledger
from .models import PurchaseTransaction, SaleTransaction


def run_bean_check(ledger_path: Path) -> tuple[bool, list[str]]:
    """Run bean-check on the ledger file.

    Returns:
        Tuple of (success, list of error messages)
    """
    try:
        result = subprocess.run(
            [*bean_argv("check"), str(ledger_path)],
            capture_output=True,
            env=bean_env(),
            text=True,
            # stderr echoes the offending ledger line, so it carries whatever
            # the payee holds; `replace` keeps a diagnostic from raising.
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if result.returncode == 0:
            return True, []

        errors = [line.strip() for line in result.stderr.strip().split("\n") if line.strip()]
        return False, errors
    except FileNotFoundError:
        raise ValueError("bean-check not found. Is beancount installed?")
    except subprocess.TimeoutExpired:
        raise ValueError("bean-check timed out")


def run_bean_query(ledger_path: Path, query: str, *, timeout: float | None = None) -> list[dict]:
    """Run bean-query and return results as list of dicts."""
    try:
        result = subprocess.run(
            [*bean_argv("query"), str(ledger_path), query, "-f", "csv"],
            capture_output=True,
            env=bean_env(),
            text=True,
            encoding="utf-8",
            timeout=120 if timeout is None else timeout,
        )
        if result.returncode != 0:
            error_msg = result.stderr.strip() or "Query failed"
            raise ValueError(error_msg)

        return parse_query_csv(result.stdout)
    except FileNotFoundError:
        raise ValueError("bean-query not found. Is beancount installed?")
    except subprocess.TimeoutExpired as exc:
        if timeout is not None:
            raise TimeoutError("bean-query timed out") from exc
        raise ValueError("bean-query timed out") from exc


def check(ledger_path: Path) -> dict:
    """Validate the ledger file."""
    if not ledger_path.exists():
        return {"status": "error", "error": "Ledger file not found"}

    success, errors = run_bean_check(ledger_path)

    if success:
        return {"status": "ok", "message": "Ledger is valid", "error_count": 0}
    else:
        return {
            "status": "error",
            "message": "Ledger has errors",
            "error_count": len(errors),
            "errors": errors[:20],
        }


def list_open_accounts(
    ledger_path: Path,
    *,
    strict: bool = False,
    opened_before: date | None = None,
    require_readable: bool = False,
) -> list[str]:
    """Return all accounts opened in the ledger via ``open`` directives.

    Useful when bean-query's posting-based aggregations miss accounts that
    have been opened but not yet posted to — a freshly seeded ledger has
    open directives and zero transactions, so
    ``SELECT account, sum(position) GROUP BY account`` returns no rows.
    ``opened_before`` leaves out accounts opened on or after that date.
    ``require_readable`` raises when the file could not be loaded at all
    (missing, or refused by the guard), which otherwise reads as no accounts.
    beancount's other load errors (an include matching nothing, a missing
    included file) leave the ledger read, so they do not raise.
    """
    from beancount.core.data import Open

    from .bean_guard import is_refusal, load_ledger

    if require_readable and not Path(ledger_path).is_file():
        raise ValueError("the ledger could not be read")
    entries, errors, _options = load_ledger(ledger_path)
    if strict and errors:
        raise ValueError("Payment detection ledger has errors; fix the ledger before selecting an account")
    if require_readable and any(is_refusal(error) for error in errors):
        raise ValueError("the ledger could not be read")
    return sorted({
        e.account for e in entries
        if isinstance(e, Open) and (opened_before is None or e.date < opened_before)
    })


@dataclass(frozen=True)
class CurrencyRules:
    """What a ledger lets a new entry post in, read by `currency_rules`."""

    # Each opened account with the currencies its `open` allows; an empty set
    # names none, so any currency posts. An account not opened is absent.
    opens: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # The currencies a `commodity` directive declares.
    commodities: frozenset[str] = frozenset()
    # One item per plugin line that runs check_commodity, holding its
    # (account, currency) ignore patterns; empty when none runs.
    commodity_checks: tuple[tuple[tuple[re.Pattern, re.Pattern], ...], ...] = ()


def currency_rules(ledger_path: Path) -> CurrencyRules:
    """The ledger's ``open`` currencies and, when it loads check_commodity,
    the commodities it declares, from one load.

    A ledger that cannot be read constrains nothing here; the checked write
    that follows refuses it.
    """
    from beancount.core.data import Commodity, Open
    from beancount.plugins.check_commodity import validate_commodity_directives

    from .bean_guard import load_ledger, plugin_functions

    entries, _errors, options = load_ledger(ledger_path)
    return CurrencyRules(
        opens={
            entry.account: frozenset(entry.currencies or ())
            for entry in entries
            if isinstance(entry, Open)
        },
        commodities=frozenset(entry.currency for entry in entries if isinstance(entry, Commodity)),
        commodity_checks=tuple(
            _commodity_ignores(config)
            for name, config in options.get("plugin") or []
            # check_commodity's own line, and pedantic's, which runs it.
            if validate_commodity_directives in plugin_functions(name)
        ),
    )


def _commodity_ignores(config: str | None) -> tuple[tuple[re.Pattern, re.Pattern], ...]:
    """check_commodity's config, a dict of account regex to currency regex it
    skips, read as a literal (the plugin itself eval()s it). A config or a
    pattern the plugin would reject ignores nothing."""
    if not config:
        return ()
    try:
        mapping = ast.literal_eval(config)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return ()
    if not isinstance(mapping, dict):
        return ()
    pairs = []
    for account, currency in mapping.items():
        try:
            pairs.append((re.compile(account), re.compile(currency)))
        except (re.error, TypeError):
            continue
    return tuple(pairs)


def undeclared_commodity(rules: CurrencyRules, currency: str, accounts: Iterable[str]) -> bool:
    """Whether check_commodity would refuse `currency` posted to `accounts`:
    no ``commodity`` directive declares it, and a check does not ignore it on
    one of the accounts. The plugin matches its patterns with ``re.match``."""
    if not rules.commodity_checks or currency in rules.commodities:
        return False
    names = list(accounts)
    for ignores in rules.commodity_checks:
        for name in names:
            if not any(account.match(name) and code.match(currency) for account, code in ignores):
                return True
    return False


def ledger_currencies(ledger_path: Path) -> tuple[str | None, frozenset[str]]:
    """The ledger's operating currency and every ISO currency a posting holds.

    The operating currency is the first ``operating_currency`` option, None
    when the ledger sets none. Held currencies are each posting's units
    currency, the set ``SELECT DISTINCT currency(units(position))`` gives,
    kept only when it is an ISO 4217 code, so a stock or fund ticker is never
    one. A ledger that cannot be read holds nothing.
    """
    operating, held = posted_currencies(ledger_path)
    return operating, frozenset(held)


def posted_currencies(ledger_path: Path) -> tuple[str | None, dict[str, date]]:
    """`ledger_currencies`, with the date of each held currency's oldest posting."""
    from .bean_guard import held_currencies, load_ledger
    from .importers.base import is_iso_currency

    entries, _errors, options = load_ledger(ledger_path)
    operating = list(options.get("operating_currency") or [])
    return (
        operating[0] if operating else None,
        {code: day for code, day in held_currencies(entries).items() if is_iso_currency(code)},
    )


def foreign_currencies(ledger_path: Path) -> frozenset[str]:
    """The ISO currencies the ledger holds other than its operating currency."""
    operating, held = ledger_currencies(ledger_path)
    return held - {operating}


# The date the shipped template opens its accounts at (data/main.beancount.tmpl).
OPEN_DATE = "2000-01-01"
OPENED_BY_KEY = "opened-by"


def _needs_figures(reader: LedgerReader) -> tuple[str | None, bool]:
    """The operating currency, and whether the ledger holds anything else.

    A ticker counts, unlike in `foreign_currencies`: it needs no exchange
    rate, but a number of shares cannot be added to an amount of money.
    """
    facts = reader.facts()
    operating = facts.operating_currency
    return operating, bool(operating) and any(code != operating for code in facts.held)


def ensure_accounts_open(ledger_path: Path, accounts, *, marker: str | None = None) -> list[str]:
    """An ``open`` directive for each of ``accounts`` the ledger has not opened.

    The caller prepends these to the batch it appends, inside the same
    `append_to_ledger` call, so they land under the same lock as the entries
    that post to them. It only ever adds: nothing is closed or renamed. With
    ``marker``, each directive carries ``opened-by: "<marker>"``, which is how
    `edit.apply_entry_changes` later knows the ``open`` was its own to remove.

    A ledger that cannot be read at all (missing, or refused by the guard)
    raises rather than answering "nothing is open", which would add a second
    ``open`` for every account it already has. A ledger that reads with
    ordinary errors, such as a failed balance assertion, still reports the
    accounts it opens.
    """
    opened = set(list_open_accounts(ledger_path, require_readable=True))
    directives: list[str] = []
    for account in accounts:
        if account in opened:
            continue
        opened.add(account)
        directive = f"{OPEN_DATE} open {account}"
        if marker:
            directive += f'\n  {OPENED_BY_KEY}: "{marker}"'
        directives.append(directive)
    return directives


class YearOutOfRange(ValueError):
    """A year whose end no date can represent."""


def account_rows_for_year(reader: LedgerReader, year: int, *, today: date) -> list[dict]:
    """Every account for one year, as the income statement and balance sheet pages show it.

    Income and expenses are the year's total. Every other account is its
    balance at the end of the year, or at the end of ``today`` in the current
    year. An account open by then with nothing to show is listed with an empty
    sum. A year with no representable end is :class:`YearOutOfRange`.
    """
    _year_end, bound = _year_bound(year, today)
    rows = reader.query(
        "SELECT account, sum(position) WHERE"
        f" (account ~ '^(Income|Expenses):' AND year = {int(year)})"
        f" OR (account !~ '^(Income|Expenses):' AND date < {bound.isoformat()})"
        " GROUP BY account",
    )
    return _with_empty_accounts(rows, reader, opened_before=bound)


def _with_empty_accounts(
    rows: list[dict], reader: LedgerReader, *, opened_before: date | None = None,
) -> list[dict]:
    seen = {r["account"] for r in rows}
    for account, opened in reader.facts().opens.items():
        if account not in seen and (opened_before is None or opened < opened_before):
            rows.append({"account": account, "sum(position)": ""})
    rows.sort(key=lambda r: r["account"])
    return rows


def _year_bound(year: int, today: date) -> tuple[date, date]:
    """``(year_end, bound)``: balances run to the day before ``bound``."""
    try:
        year_end = date(int(year) + 1, 1, 1)
    except (ValueError, OverflowError):
        raise YearOutOfRange(f"Year out of range: {year}") from None
    bound = year_end
    if int(year) == today.year:
        bound = today + timedelta(days=1)
    return year_end, bound


def all_time_rows(reader: LedgerReader) -> list[dict]:
    """Every account's all-time sum, plus each opened account with nothing posted."""
    rows = reader.query("SELECT account, sum(position) GROUP BY account ORDER BY account")
    return _with_empty_accounts(rows, reader)


def account_statement(ledger_path: Path, year: int | None, *, today: date) -> dict:
    """The income statement and balance sheet's answer: rows, and figures in the ledger's currency.

    With ``year`` the rows are `account_rows_for_year`'s and the balance date
    is the day its balances run to; without, every account's all-time sum and
    today. The answer always carries ``operating_currency``; a ledger holding
    anything other than it also gets `converted_figures` on each row and the
    answer.
    """
    with read_ledger(ledger_path) as reader:
        return _account_statement(reader, year, today=today)


def _account_statement(reader: LedgerReader, year: int | None, *, today: date) -> dict:
    if year is not None:
        rows = account_rows_for_year(reader, year, today=today)
        year_end, bound = _year_bound(year, today)
        rate_date = bound - timedelta(days=1)
    else:
        rows = all_time_rows(reader)
        year_end = bound = None
        rate_date = today
    operating, needed = _needs_figures(reader)
    answer: dict = {"status": "ok", "accounts": rows, "operating_currency": operating}
    if not needed:
        return answer
    figures = converted_figures(
        reader, operating, rate_date=rate_date, bound=bound,
        year=year, year_end=year_end,
    )
    _attach_figures(rows, figures["accounts"])
    answer["rate_date"] = rate_date.isoformat()
    answer.update(_translation(reader, operating, figures))
    return answer


def _translation(reader: LedgerReader, operating: str, figures: dict) -> dict:
    """The answer's currency translation; nothing for a ledger with no second currency.

    With shares alone the residual is what beancount's tolerance let each
    purchase be off by, and no rate would make a commodity without a cost count.
    """
    from .importers.base import is_iso_currency

    if not any(code != operating and is_iso_currency(code) for code in reader.facts().held):
        return {}
    return {
        "translation": figures["translation"],
        "translation_unavailable": figures["translation_unavailable"],
    }


def _attach_figures(rows: list[dict], figures: dict[str, dict]) -> None:
    for row in rows:
        found = figures.get(row["account"], {})
        row["converted"] = found.get("converted")
        row["unconverted"] = found.get("unconverted", [])


def _attach_cash_flow_figures(
    reader: LedgerReader, rows: list[dict], currency: str, year: int | None,
) -> None:
    """`converted_figures`' reading of income and expenses, per month."""
    from .tax import _converted_columns

    year_filter = f" AND year = {int(year)}" if year else ""
    months: dict[tuple[str, str], _Figures] = {}
    for row in reader.query(
        f"SELECT year, month, account, {_converted_columns(currency, 'date')}"
        f" WHERE {_INCOME_EXPENSES}{year_filter}"
        " GROUP BY year, month, account, posted, converted",
    ):
        month = months.setdefault((row["year"], row["month"]), _Figures())
        month.add_flow(row, currency)
    figures = {key: month.as_dict() for key, month in months.items()}
    for row in rows:
        found = figures[row["year"], row["month"]].get(row["account"], {})
        row["converted"] = found.get("converted")
        row["unconverted"] = found.get("unconverted", [])


_INCOME_EXPENSES = "account ~ '^(Income|Expenses):'"


def _native(total: Decimal, currency: str) -> str:
    return f"{total} {currency}"


class _Figures:
    """Per-account converted totals and native leftovers, as rows are folded in."""

    def __init__(self) -> None:
        self.converted: dict[str, Decimal] = {}
        self.unconverted: dict[str, dict[str, Decimal]] = {}

    def add(self, account: str, value: Decimal | None, native: tuple[Decimal, str] | None) -> None:
        if value is not None:
            self.converted[account] = self.converted.get(account, Decimal(0)) + value
        if native is not None and native[0] != 0:
            held = self.unconverted.setdefault(account, {})
            held[native[1]] = held.get(native[1], Decimal(0)) + native[0]

    def add_flow(self, row: dict, currency: str) -> tuple[Decimal, set[str]]:
        """Add one income or expense group of `tax._converted_columns`; its value and what it lacks."""
        from .tax import _fold_converted_row

        lacking: set[str] = set()
        value = _fold_converted_row(row, currency, lacking)
        native = (Decimal(row["posted_total"].strip()), row["posted"].strip()) if lacking else None
        self.add(row["account"].strip(), None if lacking else value, native)
        return value, lacking

    def as_dict(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for account in set(self.converted) | set(self.unconverted):
            value = self.converted.get(account)
            out[account] = {
                "converted": str(value) if value is not None else None,
                "unconverted": [
                    _native(total, currency)
                    for currency, total in sorted(self.unconverted.get(account, {}).items())
                    if total != 0
                ],
            }
        return out


def converted_figures(
    reader: LedgerReader, currency: str, *, rate_date: date, bound: date | None,
    year: int | None, year_end: date | None = None, balance_sheet: bool = True,
) -> dict:
    """Each account in ``currency``, and the currency translation that ties them.

    Income and expenses convert each posting's weight at its own date, as the
    tax estimate does. Every other account converts at ``rate_date``: an ISO
    currency its units, any other commodity held at cost its cost, so
    securities are never valued at market here; a commodity held without a
    cost does not convert. ``bound`` (exclusive) is where the balances stop,
    None for all time; with ``year`` an income or expense account is that
    year's postings, which may run past ``bound``. What does not convert is
    left out of ``converted`` and listed per account in ``unconverted``.

    ``translation`` is ``-(B + E)``: B the balance-sheet accounts at
    ``rate_date``, E every income and expense posting before ``bound`` at its
    own date. Each transaction balances by weight, so the residual is the
    effect of exchange rates alone. It is None, with the currencies named in
    ``translation_unavailable``, while anything B or E covers did not convert.
    Without ``balance_sheet`` only income and expenses are read.
    """
    from .importers.base import is_iso_currency
    from .tax import _converted_columns, _fold_converted_row

    figures = _Figures()
    # Other years' flows count towards the translation alone.
    earlier = _Figures()
    missing: set[str] = set()
    total = Decimal(0)

    flow_where = [_INCOME_EXPENSES]
    flow_targets = ["account"]
    flow_groups = ["account"]
    if year is not None:
        flow_where.append(f"date < {year_end.isoformat()}")
        flow_targets.append("year")
        flow_groups.append("year")
    if bound is not None:
        flow_targets.append(f"date < {bound.isoformat()} AS through")
        flow_groups.append("through")
    flow_rows = reader.query(
        f"SELECT {', '.join(flow_targets)}, {_converted_columns(currency, 'date')}"
        f" WHERE {' AND '.join(flow_where)}"
        f" GROUP BY {', '.join(flow_groups)}, posted, converted",
    )
    for row in flow_rows:
        in_year = year is None or int(row["year"]) == int(year)
        through = bound is None or row["through"].strip().upper() == "TRUE"
        value, lacking = (figures if in_year else earlier).add_flow(row, currency)
        if through:
            total += value
            missing |= lacking

    if balance_sheet:
        day = rate_date.isoformat()
        cost = f"convert(cost(position), '{currency}', {day})"
        where = "account !~ '^(Income|Expenses):'"
        if bound is not None:
            where += f" AND date < {bound.isoformat()}"
        balance_rows = reader.query(
            f"SELECT account, {_converted_columns(currency, day, 'units(position)')},"
            f" currency(cost(position)) AS costed, sum(number(cost(position))) AS cost_total,"
            f" currency({cost}) AS cost_converted, sum(number({cost})) AS cost_converted_total"
            f" WHERE {where}"
            " GROUP BY account, posted, converted, costed, cost_converted",
        )
        for row in balance_rows:
            account = row["account"].strip()
            posted = row["posted"].strip()
            units = Decimal(row["posted_total"].strip())
            if units == 0:
                continue
            lacking = set()
            if is_iso_currency(posted):
                value = _fold_converted_row(row, currency, lacking)
            elif row["costed"].strip() != posted:
                value = _fold_converted_row({
                    "posted": row["costed"], "converted": row["cost_converted"],
                    "posted_total": row["cost_total"],
                    "converted_total": row["cost_converted_total"],
                }, currency, lacking)
            else:
                lacking.add(posted)
                value = Decimal(0)
            total += value
            missing |= lacking
            figures.add(account, None if lacking else value, (units, posted) if lacking else None)

    return {
        "accounts": figures.as_dict(),
        "translation": None if missing or not balance_sheet else str(Decimal(0) - total),
        "translation_unavailable": sorted(missing),
    }


def bql_string(value: str) -> str:
    """A BQL string literal holding ``value`` exactly.

    beanquery reads ``'...'`` and ``"..."`` with no escape in either: a doubled
    quote stays two characters. So the value goes in the quote it does not
    contain, and a value holding both has no literal (``ValueError``).
    """
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    raise ValueError("BQL has no string literal for a value holding both quote characters")


def bql_regex(pattern: str) -> str:
    """A BQL string literal for a regular expression, any quotes kept.

    A pattern holding both quote characters is double-quoted with each ``"``,
    escaped or not, written as the regex escape ``\\x22``.
    """
    if "'" not in pattern or '"' not in pattern:
        return bql_string(pattern)
    out = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "\\" and i + 1 < len(pattern):
            pair = pattern[i:i + 2]
            out.append(r"\x22" if pair == '\\"' else pair)
            i += 2
            continue
        out.append(r"\x22" if char == '"' else char)
        i += 1
    return '"' + "".join(out) + '"'


def bql_equals(column: str, value: str) -> str:
    """A BQL condition that ``column`` equals ``value``, whatever quotes it holds."""
    try:
        return f"{column} = {bql_string(value)}"
    except ValueError:
        # BQL's ~ ignores case, so the value is held case-sensitive.
        pattern = "^(?-i:" + re.escape(value) + r")\Z"
        return f"{column} ~ {bql_regex(pattern)}"


def exact_account_pattern(account: str) -> str:
    """A regex for one account and its sub-accounts, the name read literally.

    BQL's ``~`` searches without case, so the name is held case-sensitive
    inside ``(?-i:...)``.
    """
    return f"^(?-i:{re.escape(account)})(:|$)"


def search_transactions(
    ledger_path: Path, text: str | None = None, *, account: str | None = None,
    exact_account: str | None = None,
    year: int | None = None, limit: int | None = None, offset: int = 0,
    timeout: float | None = None, show_transfers: bool = False,
) -> list[dict]:
    """Read the same posting rows for the transactions page and global search.

    ``text`` is found literally and without regard to case in the payee or the
    narration; ``#tag`` matches a tag instead.
    ``account`` is a regular expression; ``exact_account`` is an account name
    and matches that account and its subtree only. ``tags`` is a list of tag
    names, empty for an untagged entry.

    With no account the rows are the Income and Expenses postings.
    ``show_transfers`` adds each entry that has neither, as one row holding
    one of its postings (`_transfer_posting`) and ``transfer: True``. With an
    account it changes nothing.
    """
    conditions = []
    transfers = show_transfers and not account and not exact_account
    if account:
        conditions.append(f"account ~ {bql_regex(account)}")
    if exact_account:
        conditions.append(f"account ~ {bql_regex(exact_account_pattern(exact_account))}")
    if transfers:
        conditions.append(
            f"({_INCOME_EXPENSES} OR joinstr(other_accounts) !~ '(^|,)(Income|Expenses):')",
        )
    elif not account and not exact_account:
        conditions.append(_INCOME_EXPENSES)
    if year:
        conditions.append(f"year = {int(year)}")
    if text:
        if text.startswith("#"):
            try:
                conditions.append(f"{bql_string(text[1:])} IN tags")
            except ValueError:
                # No tag can hold a quote.
                conditions.append("FALSE")
        else:
            pattern = bql_regex(re.escape(text))
            conditions.append(f"(payee ~ {pattern} OR narration ~ {pattern})")
    where = " WHERE " + " AND ".join(conditions)
    bql = (
        "SELECT date, flag, payee, narration, account, position, tags,"
        " entry_meta('id') as id"
        f"{', id as entry, number' if transfers else ''}"
        f"{where} ORDER BY date DESC"
    )
    with read_ledger(ledger_path, timeout=timeout) as reader:
        rows = reader.query(bql)
    if transfers:
        rows = _one_row_per_transfer(rows)
    for row in rows:
        # The CSV joins the set with commas, which no tag name can contain.
        row["tags"] = [tag for tag in (row.get("tags") or "").split(",") if tag]
    return rows[offset:offset + limit] if limit is not None else rows[offset:]


def _one_row_per_transfer(rows: list[dict]) -> list[dict]:
    """The rows with each transfer's postings reduced to one, in the same order.

    ``entry`` is beancount's id for the directive, since a hand-typed entry
    may carry no ``id:`` of its own. It and ``number`` are dropped.
    """
    out: list[dict] = []
    transfers: dict[str, list[dict]] = {}
    for row in rows:
        entry = row.pop("entry")
        if re.match("(Income|Expenses):", row["account"]):
            del row["number"]
            out.append(row)
            continue
        postings = transfers.get(entry)
        if postings is None:
            postings = transfers[entry] = []
            out.append({"entry": entry})
        postings.append(row)
    return [
        _transfer_posting(transfers[row["entry"]]) if "entry" in row else row
        for row in out
    ]


def _transfer_posting(postings: list[dict]) -> dict:
    """The posting a transfer is listed by: an Assets or Liabilities one, and
    of those the first the money leaves."""
    own = [p for p in postings if re.match("(Assets|Liabilities):", p["account"])] or postings
    leaving = [p for p in own if Decimal(p["number"].strip() or 0) < 0]
    row = {key: value for key, value in (leaving or own)[0].items() if key != "number"}
    row["transfer"] = True
    return row


def balances(ledger_path: Path, account: str | None = None) -> dict:
    """Show account balances."""
    if account:
        query = f"SELECT account, sum(position) WHERE account ~ {bql_regex(account)} GROUP BY account ORDER BY account"
    else:
        query = "SELECT account, sum(position) GROUP BY account ORDER BY account"

    try:
        rows = run_bean_query(ledger_path, query)
        return {
            "status": "ok",
            "account_count": len(rows),
            "balances": rows,
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}


def query(ledger_path: Path, bql: str) -> dict:
    """Run a BQL query."""
    try:
        rows = run_bean_query(ledger_path, bql)
        return {
            "status": "ok",
            "row_count": len(rows),
            "results": rows,
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}


def report(
    ledger_path: Path, report_type: str, year: int | None = None, *, today: date | None = None,
) -> dict:
    """Generate a financial report.

    Each row also carries its figure in the ledger's operating currency when
    the ledger holds anything else (see `converted_figures`); the balance
    sheet converts at the year's last day, or ``today`` with no year, and adds
    the currency translation when the ledger holds a second currency.
    """
    if report_type == "income-statement":
        year_filter = f"\n            AND year = {year}" if year else ""
        bql = f"""
            SELECT account, sum(position)
            WHERE account ~ '^(Income|Expenses):'{year_filter}
            GROUP BY account
            ORDER BY account
        """
    elif report_type == "cash-flow":
        year_filter = f"\n            AND year = {year}" if year else ""
        bql = f"""
            SELECT year, month, account, sum(position)
            WHERE account ~ '^(Income|Expenses):'{year_filter}
            GROUP BY year, month, account
            ORDER BY year, month, account
        """
    elif report_type == "balance-sheet":
        # A balance sheet for a year is the balance at its end.
        date_filter = ""
        if year:
            try:
                year_end = date(year + 1, 1, 1)
            except (ValueError, OverflowError):
                return {"status": "error", "error": f"Year out of range: {year}"}
            date_filter = f"\n            AND date < {year_end.isoformat()}"
        bql = f"""
            SELECT account, sum(position)
            WHERE account ~ '^(Assets|Liabilities|Equity):'{date_filter}
            GROUP BY account
            ORDER BY account
        """
    else:
        return {"status": "error", "error": f"Unknown report type: {report_type}"}

    try:
        with read_ledger(ledger_path) as reader:
            rows = reader.query(bql)
            result = {
                "status": "ok",
                "report_type": report_type,
                "year": year,
                "row_count": len(rows),
                "results": rows,
            }
            result.update(_report_figures(reader, report_type, year, rows, today))
            return result
    except ValueError as e:
        return {"status": "error", "error": str(e)}


def _report_figures(
    reader: LedgerReader, report_type: str, year: int | None, rows: list[dict], today: date | None,
) -> dict:
    operating, needed = _needs_figures(reader)
    if not needed:
        return {"operating_currency": operating}
    if report_type == "cash-flow":
        _attach_cash_flow_figures(reader, rows, operating, year)
        return {"operating_currency": operating}
    balance_sheet = report_type == "balance-sheet"
    year_end = date(year + 1, 1, 1) if year else None
    rate_date = year_end - timedelta(days=1) if year_end else (today or date.today())
    figures = converted_figures(
        reader, operating, rate_date=rate_date,
        bound=year_end if balance_sheet else None, year=year, year_end=year_end,
        balance_sheet=balance_sheet,
    )
    _attach_figures(rows, figures["accounts"])
    out = {"operating_currency": operating}
    if balance_sheet:
        out["rate_date"] = rate_date.isoformat()
        out.update(_translation(reader, operating, figures))
    return out


def lots(ledger_path: Path, symbol: str) -> dict:
    """Show open lots for a security symbol."""
    symbol = symbol.upper()
    bql = f"""
        SELECT account, units(position), cost(position), cost_date
        WHERE {bql_equals("currency", symbol)}
        ORDER BY account, cost_date
    """

    try:
        rows = run_bean_query(ledger_path, bql)
        return {
            "status": "ok",
            "symbol": symbol,
            "lot_count": len(rows),
            "lots": rows,
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}


# Float units: what is left of a purchase below this is nothing.
_UNIT_EPSILON = 1e-9

# Totals within this are one cost, for telling a split from a purchase.
_COST_EPSILON = Decimal("0.01")


def _lot_date(lot: tuple) -> date:
    return date.fromisoformat(lot[3])


class _LotBook:
    """Where each lot's shares came from: purchase lots, oldest first.

    A bought lot comes from itself. A lot made by a transfer, a merge or a
    split comes from the lots it was made of, and a reduction takes from the
    front, so a sale from a merged lot disposes of the oldest shares first.
    """

    def __init__(self) -> None:
        self._origins: dict[tuple, list[list]] = {}

    def add(self, lot: tuple, entries: list[tuple[tuple, Decimal]]) -> None:
        held = self._origins.setdefault(lot, [])
        held.extend([origin, units] for origin, units in entries if units > 0)
        held.sort(key=lambda entry: _lot_date(entry[0]))

    def take(self, lot: tuple, units: Decimal) -> list[tuple[tuple, Decimal]]:
        taken = []
        held = self._origins.get(lot, [])
        while units > 0 and held:
            origin, available = held[0]
            used = min(units, available)
            taken.append((origin, used))
            units -= used
            if used == available:
                held.pop(0)
            else:
                held[0][1] = available - used
        if units > 0:
            taken.append((lot, units))
        return taken


def _split_entries(entries, units):
    """``entries`` as the first ``units`` of them and the rest."""
    head, tail = [], []
    for origin, available in entries:
        used = min(units, available)
        if used > 0:
            head.append((origin, used))
        if available > used:
            tail.append((origin, available - used))
        units -= used
    return head, tail


def parse_transactions_for_wash_sales(
    ledger_path: Path, year: int
) -> tuple[list[SaleTransaction], list[PurchaseTransaction], int, int]:
    """Read loss sales and purchases, from the ledger's start, for wash sale detection.

    Only postings held at cost on an ``Assets:`` account count, so cash legs
    are neither sales nor purchases. Proceeds come from the sale's price
    annotation; a reduction with no price (a transfer, or a sale booked
    without ``@``) has no proceeds to compare, and is counted in the third
    value rather than dropped unseen.

    Not every addition of shares is an acquisition (26 CFR 1.1091-1(f)):
    shares moved between the user's own accounts (an unpriced reduction, or
    one priced only for its value, and an addition of the same symbol at the
    same cost in one transaction), a split (the same symbol in and out at the
    same total cost) and an opening balance against ``Equity:`` are not
    purchases; opening balances are counted in the fourth value, for the year.
    A purchase is dated by its lot's date, so shares brought in with their
    original cost date count when they were acquired. A reinvested dividend
    is a purchase.

    Every sale and purchase up to 30 days past the year is returned, so that
    ``detect_wash_sales`` can match earlier sales first (1.1091-1(b), (e)).
    A query failure raises ``ValueError``.
    """
    end = date(year, 12, 31) + timedelta(days=30)
    # Numeric columns, not rendered amounts: beanquery 0.2 refuses to compare
    # an amount with a number, and a rendered amount has to be scraped back.
    query = (
        "SELECT id, date, account, currency, number, cost_number, cost_currency,"
        " cost_date, number(price) AS price_number, currency(price) AS price_currency,"
        " other_accounts"
        " WHERE cost_number IS NOT NULL"
        f" AND date <= {end.isoformat()}"
        " AND account ~ '^Assets:'"
        " ORDER BY date"
    )

    transactions: dict[str, list[dict]] = {}
    for row in run_bean_query(ledger_path, query):
        transactions.setdefault(row["id"], []).append(row)

    book = _LotBook()
    sales: list[SaleTransaction] = []
    purchases: list[PurchaseTransaction] = []
    disposed: dict[tuple[date, str], set] = {}
    unpriced_reductions = 0
    acquisitions_not_purchases = 0

    for postings in transactions.values():
        day = date.fromisoformat(postings[0]["date"])
        rows = [_posting(row) for row in postings]
        additions = [r for r in rows if r["units"] > 0]
        reductions = [r for r in rows if r["units"] < 0]

        # Units added per (symbol, cost): what a reduction priced only for its
        # value may pair with as a transfer.
        added: dict[tuple, Decimal] = {}
        for r in additions:
            added[r["key"]] = added.get(r["key"], Decimal(0)) + r["units"]

        # Origins of the shares moved out of each (symbol, cost) here.
        moved: dict[tuple, list[tuple[tuple, Decimal]]] = {}
        for r in reductions:
            units = -r["units"]
            taken = book.take(r["lot"], units)
            priced = r["price"] is not None
            paired = min(units, added.get(r["key"], Decimal(0))) if priced else units
            if priced:
                added[r["key"]] = added.get(r["key"], Decimal(0)) - paired
            moved_part, sold_part = _split_entries(taken, paired)
            moved.setdefault(r["key"], []).extend(moved_part)
            if not priced and day.year == year:
                unpriced_reductions += 1
            if not sold_part:
                continue
            sold_units = units - paired
            lots = frozenset(origin for origin, _ in sold_part) | {r["lot"]}
            disposed.setdefault((day, r["symbol"]), set()).update(lots)
            sale = _loss_sale(r, day, sold_units, lots)
            if sale is not None:
                sales.append(sale)

        # Transfers: the same symbol at the same cost, moved out and in.
        origins_by_addition: list[list[tuple[tuple, Decimal]]] = []
        leftover: list[Decimal] = []
        for r in additions:
            pool = moved.get(r["key"], [])
            transferred = min(r["units"], sum((u for _, u in pool), Decimal(0)))
            entries, moved[r["key"]] = _split_entries(pool, transferred)
            origins_by_addition.append(list(entries))
            leftover.append(r["units"] - transferred)

        # Splits: what is left of a symbol in and out at the same total cost.
        for symbol in {r["symbol"] for r in additions}:
            pool = [
                (origin, units, key[1])
                for key, entries in moved.items() if key[0] == symbol
                for origin, units in entries
            ]
            pool_cost = sum((units * cost for _, units, cost in pool), Decimal(0))
            indexes = [i for i, r in enumerate(additions) if r["symbol"] == symbol and leftover[i] > 0]
            added_cost = sum((leftover[i] * additions[i]["cost"] for i in indexes), Decimal(0))
            if not pool or not indexes or abs(pool_cost - added_cost) > _COST_EPSILON:
                continue
            # Each new lot comes from every old one, in proportion to cost.
            for i in indexes:
                origins_by_addition[i].extend(
                    (origin, leftover[i] * units * cost / pool_cost)
                    for origin, units, cost in pool
                )
                leftover[i] = Decimal(0)

        for r, entries, bought in zip(additions, origins_by_addition, leftover):
            book.add(r["lot"], entries + [(r["lot"], bought)])
            if bought <= 0:
                continue
            opening = any(
                account.strip().startswith("Equity:")
                for account in (r["other_accounts"] or "").split(",")
            )
            if opening:
                if day.year == year:
                    acquisitions_not_purchases += 1
                continue
            # The lot's date is when the shares were acquired: a lot brought in
            # with its original date counts then, not on the day it was entered.
            purchases.append(PurchaseTransaction(
                date=_lot_date(r["lot"]), account=r["account"], symbol=r["symbol"],
                units=float(bought), cost=float(bought * r["cost"]), lot=r["lot"],
            ))

    for sale in sales:
        sale.excluded_lots = frozenset(disposed[(sale.date, sale.symbol)])
    return sales, purchases, unpriced_reductions, acquisitions_not_purchases


def _posting(row: dict) -> dict:
    """One at-cost posting, with its lot and a price only when it is a sale price."""
    cost = Decimal(row["cost_number"].strip())
    price = (row.get("price_number") or "").strip()
    if not price or row.get("price_currency") != row.get("cost_currency"):
        price = None
    return {
        "account": row["account"],
        "symbol": row["currency"],
        "units": Decimal(row["number"].strip()),
        "cost": cost,
        "price": Decimal(price) if price else None,
        "key": (row["currency"], cost),
        "lot": (row["account"], row["currency"], cost, row["cost_date"]),
        "other_accounts": row.get("other_accounts"),
    }


def _loss_sale(
    posting: dict, day: date, units: Decimal, lots: frozenset,
) -> SaleTransaction | None:
    """Sold units of a priced reduction as a ``SaleTransaction``, or None when no loss."""
    proceeds = float(units * posting["price"])
    cost_basis = float(units * posting["cost"])
    gain_loss = proceeds - cost_basis
    if gain_loss >= 0:
        return None
    return SaleTransaction(
        date=day, account=posting["account"], symbol=posting["symbol"],
        units=float(units), proceeds=proceeds, cost_basis=cost_basis,
        gain_loss=gain_loss, acquired=min(_lot_date(lot) for lot in lots),
    )


def detect_wash_sales(
    sales: list[SaleTransaction],
    purchases: list[PurchaseTransaction],
    year: int,
) -> list[dict]:
    """Detect wash sale violations, and how much of each loss they disallow.

    A loss is disallowed when substantially identical stock is acquired within
    30 days before or after the day of the sale, that day included (26 U.S.C.
    §1091(a)). Losses are taken in the order of disposition, same-day ones in
    the order the sold shares were acquired (26 CFR 1.1091-1(b)). Each loss is
    matched with the purchases in its window in the order they were made, one
    bought share per sold share, and a bought share used for one loss is not
    used for another (1.1091-1(c)-(e)). Only the loss on the matched shares is
    disallowed. Shares the sale's own transaction disposes of are never the
    replacement, nor are any shares of that symbol sold the same day (#1051).

    Every sale given is matched, so an earlier sale can use up a purchase, but
    only ``year``'s sales are reported. Substantially identical means the same
    symbol here: options, warrants and short sales are not covered.
    """
    remaining = [p.units for p in purchases]
    in_purchase_order = sorted(range(len(purchases)), key=lambda i: purchases[i].date)
    violations = []

    for sale in sorted(sales, key=lambda s: (s.date, s.acquired or s.date)):
        window_start = sale.date - timedelta(days=30)
        window_end = sale.date + timedelta(days=30)
        unmatched = sale.units
        matched: list[tuple[PurchaseTransaction, float]] = []
        for i in in_purchase_order:
            if unmatched <= _UNIT_EPSILON:
                break
            purchase = purchases[i]
            if purchase.symbol != sale.symbol:
                continue
            if not window_start <= purchase.date <= window_end:
                continue
            if purchase.lot is not None and purchase.lot in sale.excluded_lots:
                continue
            take = min(remaining[i], unmatched)
            if take <= _UNIT_EPSILON:
                continue
            remaining[i] -= take
            unmatched -= take
            matched.append((purchase, take))

        if not matched or sale.date.year != year:
            continue
        units_disallowed = sale.units - max(unmatched, 0.0)
        disallowed = sale.gain_loss * units_disallowed / sale.units
        violations.append({
            "sale_date": sale.date.isoformat(),
            "symbol": sale.symbol,
            "units_sold": sale.units,
            "loss_amount": round(sale.gain_loss, 2),
            "units_disallowed": round(units_disallowed, 8),
            "disallowed_loss": round(disallowed, 2),
            "deductible_loss": round(sale.gain_loss - disallowed, 2),
            "triggering_purchases": [
                {
                    "date": purchase.date.isoformat(),
                    "units": purchase.units,
                    "units_matched": round(take, 8),
                    "days_from_sale": (purchase.date - sale.date).days,
                }
                for purchase, take in matched
            ],
        })

    return violations


def wash_sales(ledger_path: Path, year: int | None = None) -> dict:
    """Detect potential wash sale violations."""
    year = year or date.today().year

    try:
        sales, purchases, unpriced_reductions, acquisitions_not_purchases = (
            parse_transactions_for_wash_sales(ledger_path, year)
        )
        violations = detect_wash_sales(sales, purchases, year)

        return {
            "status": "ok",
            "year": year,
            "sales_with_losses": sum(1 for sale in sales if sale.date.year == year),
            "unpriced_reductions": unpriced_reductions,
            "acquisitions_not_purchases": acquisitions_not_purchases,
            "violation_count": len(violations),
            "violations": violations,
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}
