"""Exchange rates: NBP and ECB, stored as published, written as beancount prices.

Two sources, each quoting against its own home currency. NBP table A gives the
PLN mid rate for one unit of a foreign currency (``base`` the foreign code,
``quote`` PLN). The ECB gives foreign units for one euro, and is stored that
way round (``base`` EUR, ``quote`` the foreign code), so a stored row always
reads as the source's own statement and its ``ref`` names the table an auditor
checks against. Nothing here inverts a rate: beancount's price map serves the
inverse pair, so a USD ledger converts PLN through ``price USD x PLN``.

``money_fx_rates`` keeps every rate ever fetched. A row is never deleted or
overwritten: a refetch that disagrees is logged as ``fx_rate_conflict`` and
the stored value stays, since NBP corrects by publishing a new table.
``money_fx_coverage`` holds the range of days the sync has fetched, since the
stored rates alone do not say so: issuing an invoice stores a few days of its own.

``fx-prices.beancount`` sits beside the ledgers it serves, in the ledgers
folder, because an ``include`` is resolved from the including ledger's folder
and the ledger guard refuses anything outside it. It is append-only and holds
each stored rate once, keyed on (date, base, quote, source). A ledger gets
``include "fx-prices.beancount"`` once, and only after the file holds a price,
because an include naming a missing file is an error for every reader.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from .importers.base import is_iso_currency

logger = logging.getLogger(__name__)

SOURCES = ("NBP", "ECB")
QUOTE_CURRENCY = {"NBP": "PLN", "ECB": "EUR"}
PRICE_FILE_NAME = "fx-prices.beancount"
INCLUDE_LINE = f'include "{PRICE_FILE_NAME}"'
FETCH_TIMEOUT_SECONDS = 10.0
# The NBP API refuses a range longer than this.
NBP_MAX_RANGE_DAYS = 93
# How far back a lookup or a first sync reaches for a rate.
BACKFILL_DAYS = 10
# How far back a sync reaches for a gap, an older posting or an older stored rate.
MAX_CATCH_UP_DAYS = 366
_MAX_BODY_BYTES = 1 << 20
CROSS_PLACES = Decimal("0.000001")

NBP_URL = "https://api.nbp.pl/api/exchangerates/rates/a/{code}/{start}/{end}/?format=json"
ECB_URL = (
    "https://data-api.ecb.europa.eu/service/data/EXR/D.{code}.EUR.SP00.A"
    "?startPeriod={start}&endPeriod={end}&format=csvdata"
)
_NBP_TABLE_RE = re.compile(r"\d{1,3}/A/NBP/\d{4}")
_HEADER = (
    "; Exchange rates written by Istota from money_fx_rates. New rates are\n"
    "; appended; a rate already here is not written again.\n"
)
_PRICE_KEY_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2})[ \t]+price[ \t]+([A-Z]{3})[ \t]+\S+[ \t]+([A-Z]{3})[ \t]*\n'
    r'[ \t]+source:[ \t]+"([^"\n]*)"',
    re.MULTILINE,
)
_INCLUDE_RE = re.compile(rf"^include[ \t]+\"{re.escape(PRICE_FILE_NAME)}\"", re.MULTILINE)


@dataclass(frozen=True)
class FxRate:
    source: str
    base: str
    quote: str
    rate_date: date
    rate: Decimal
    ref: str

    def as_dict(self) -> dict:
        return {
            "source": self.source, "base": self.base, "quote": self.quote,
            "rate_date": self.rate_date.isoformat(), "rate": str(self.rate), "ref": self.ref,
        }


class FxFetchError(RuntimeError):
    """A source answered with an error or with something that is not its format."""


class FxRateUnavailable(LookupError):
    """No rate for ``base`` in the window before ``day``, after trying to fetch one."""

    def __init__(self, source: str, base: str, day: date, *, detail: str = ""):
        self.source = source
        self.base = base
        self.day = day
        if source == "NBP":
            message = (
                f"NBP table A has no {base} rate in the {BACKFILL_DAYS} days before "
                f"{day.isoformat()}. Currencies NBP lists only in table B are not supported."
            )
        else:
            message = (
                f"No {source} rate for {base} in the {BACKFILL_DAYS} days before "
                f"{day.isoformat()}."
            )
        if detail:
            message += f" ({detail})"
        super().__init__(message)


def pair_for(source: str, currency: str) -> tuple[str, str]:
    """The stored ``(base, quote)`` for a foreign ``currency`` from ``source``."""
    if source == "NBP":
        return currency, "PLN"
    return "EUR", currency


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _positive_rate(value, where: str) -> Decimal:
    try:
        rate = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise FxFetchError(f"{where}: a rate is not a number") from None
    if not rate.is_finite() or rate <= 0:
        raise FxFetchError(f"{where}: a rate is not a positive number")
    return rate


def _iso_day(value, where: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise FxFetchError(f"{where}: a date is not YYYY-MM-DD") from None


def parse_nbp(payload, code: str) -> list[FxRate]:
    """NBP's table A answer for one currency, as rates PLN per one ``code``."""
    where = f"NBP {code}"
    if not isinstance(payload, dict) or not isinstance(payload.get("rates"), list):
        raise FxFetchError(f"{where}: the answer has no rates list")
    if str(payload.get("code", "")).upper() != code:
        raise FxFetchError(f"{where}: the answer is for another currency")
    rates: list[FxRate] = []
    for row in payload["rates"]:
        if not isinstance(row, dict):
            raise FxFetchError(f"{where}: a rate is not an object")
        ref = row.get("no")
        if not isinstance(ref, str) or not _NBP_TABLE_RE.fullmatch(ref):
            raise FxFetchError(f"{where}: a rate has no table A number")
        rates.append(FxRate(
            source="NBP", base=code, quote="PLN",
            rate_date=_iso_day(row.get("effectiveDate"), where),
            rate=_positive_rate(row.get("mid"), where), ref=ref,
        ))
    return rates


def parse_ecb(text: str, code: str) -> list[FxRate]:
    """The ECB's CSV answer for one currency, as rates ``code`` per one euro."""
    where = f"ECB {code}"
    if not text.strip():
        return []
    reader = csv.DictReader(io.StringIO(text))
    missing = {"CURRENCY", "CURRENCY_DENOM", "TIME_PERIOD", "OBS_VALUE"} - set(reader.fieldnames or ())
    if missing:
        raise FxFetchError(f"{where}: the CSV has no {', '.join(sorted(missing))} column")
    ref = f"ECB EXR D.{code}.EUR.SP00.A"
    rates: list[FxRate] = []
    for row in reader:
        if row["CURRENCY"] != code or row["CURRENCY_DENOM"] != "EUR":
            raise FxFetchError(f"{where}: the CSV holds another series")
        if not (row["OBS_VALUE"] or "").strip():
            continue
        rates.append(FxRate(
            source="ECB", base="EUR", quote=code,
            rate_date=_iso_day(row["TIME_PERIOD"], where),
            rate=_positive_rate(row["OBS_VALUE"].strip(), where), ref=ref,
        ))
    return rates


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def _ranges(start: date, end: date, span: int) -> list[tuple[date, date]]:
    out = []
    while start <= end:
        stop = min(end, start + timedelta(days=span - 1))
        out.append((start, stop))
        start = stop + timedelta(days=1)
    return out


def _get(client, url: str, where: str):
    """The response, or None for a 404 (no table in the range)."""
    import httpx

    try:
        response = client.get(url)
    except httpx.HTTPError as exc:
        raise FxFetchError(f"{where}: {type(exc).__name__}") from None
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise FxFetchError(f"{where}: HTTP {response.status_code}")
    if len(response.content) > _MAX_BODY_BYTES:
        raise FxFetchError(f"{where}: the answer is too large")
    return response


def _client():
    import httpx

    return httpx.Client(
        timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=False,
        headers={"User-Agent": "istota-money", "Accept": "application/json, text/csv"},
    )


def fetch_rates(
    source: str, currencies: list[str], start: date, end: date, *, client=None,
) -> list[FxRate]:
    """Every published rate for ``currencies`` from ``start`` to ``end``.

    One request per currency, and for NBP per range of at most 93 days. A 404
    is a range with no table, not an error. ``end`` is held to today, since
    neither source publishes ahead. Raises `FxFetchError`.
    """
    if source not in SOURCES:
        raise ValueError(f"unknown exchange-rate source {source!r}")
    end = min(end, date.today())
    if start > end:
        return []
    own = client is None
    client = client or _client()
    rates: list[FxRate] = []
    try:
        for code in currencies:
            if not is_iso_currency(code) or code == QUOTE_CURRENCY[source]:
                raise ValueError(f"{source} cannot quote {code!r}")
            if source == "NBP":
                for lo, hi in _ranges(start, end, NBP_MAX_RANGE_DAYS):
                    where = f"NBP {code} {lo}..{hi}"
                    url = NBP_URL.format(code=code.lower(), start=lo, end=hi)
                    response = _get(client, url, where)
                    if response is None:
                        continue
                    try:
                        payload = response.json(parse_float=Decimal)
                    except ValueError:
                        raise FxFetchError(f"{where}: the answer is not JSON") from None
                    rates.extend(parse_nbp(payload, code))
            else:
                where = f"ECB {code} {start}..{end}"
                url = ECB_URL.format(code=code, start=start, end=end)
                response = _get(client, url, where)
                if response is not None:
                    rates.extend(parse_ecb(response.text, code))
    finally:
        if own:
            client.close()
    return [r for r in rates if start <= r.rate_date <= end]


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


def _row_rate(row) -> FxRate:
    return FxRate(
        source=row["source"], base=row["base"], quote=row["quote"],
        rate_date=date.fromisoformat(row["rate_date"]), rate=Decimal(row["rate"]),
        ref=row["ref"],
    )


def store_rates(conn, rates: list[FxRate]) -> tuple[list[FxRate], list[dict]]:
    """Insert rates not stored yet. Returns ``(inserted, conflicts)``.

    A stored rate is never changed: one that disagrees with the refetch is
    logged as ``fx_rate_conflict`` and reported, and the stored value stays.
    """
    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    inserted: list[FxRate] = []
    conflicts: list[dict] = []
    for rate in rates:
        key = (rate.source, rate.base, rate.quote, rate.rate_date.isoformat())
        cur = conn.execute(
            "INSERT OR IGNORE INTO money_fx_rates "
            "(source, base, quote, rate_date, rate, ref, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (*key, str(rate.rate), rate.ref, fetched_at),
        )
        if cur.rowcount:
            inserted.append(rate)
            continue
        stored = conn.execute(
            "SELECT rate, ref FROM money_fx_rates "
            "WHERE source = ? AND base = ? AND quote = ? AND rate_date = ?",
            key,
        ).fetchone()
        if stored is not None and Decimal(stored["rate"]) != rate.rate:
            logger.warning(
                "fx_rate_conflict source=%s base=%s quote=%s date=%s stored=%s fetched=%s",
                *key, stored["rate"], rate.rate,
            )
            conflicts.append({
                "source": rate.source, "base": rate.base, "quote": rate.quote,
                "rate_date": key[3], "stored": stored["rate"], "fetched": str(rate.rate),
            })
    return inserted, conflicts


def _lookup(conn, source, base, quote, day: date, op: str) -> FxRate | None:
    row = conn.execute(
        "SELECT * FROM money_fx_rates WHERE source = ? AND base = ? AND quote = ? "
        f"AND rate_date {op} ? ORDER BY rate_date DESC LIMIT 1",
        (source, base, quote, day.isoformat()),
    ).fetchone()
    return _row_rate(row) if row is not None else None


def rate_on_or_before(conn, source: str, base: str, quote: str, day: date) -> FxRate | None:
    """The latest stored rate dated ``day`` or earlier. Reads the store only."""
    return _lookup(conn, source, base, quote, day, "<=")


def rate_before(
    conn, source: str, base: str, quote: str, day: date, *, fetch: bool = True, client=None,
) -> FxRate | None:
    """The latest rate dated before ``day``: the last working day before it.

    With ``fetch``, a stored rate in the ``BACKFILL_DAYS`` before ``day`` is
    answered only when no newer table can exist: it is dated the day before,
    or no weekday lies between it and ``day``. Otherwise the days after it
    (or the whole window, with none stored) are fetched and stored first. A
    source with nothing newer (a 404 or an empty answer) leaves the stored
    rate; a failed fetch, or a window still empty, raises `FxRateUnavailable`.
    With ``fetch=False`` it reads the store alone and may answer an older
    rate or None.
    """
    stored = _lookup(conn, source, base, quote, day, "<")
    floor = day - timedelta(days=BACKFILL_DAYS)
    recent = stored is not None and stored.rate_date >= floor
    if not fetch:
        return stored
    if recent and not _weekday_between(stored.rate_date, day):
        return stored
    start = stored.rate_date + timedelta(days=1) if recent else floor
    foreign = base if source == "NBP" else quote
    try:
        rates = fetch_rates(source, [foreign], start, day - timedelta(days=1), client=client)
    except (FxFetchError, ValueError) as exc:
        raise FxRateUnavailable(source, foreign, day, detail=str(exc)) from exc
    store_rates(conn, rates)
    stored = _lookup(conn, source, base, quote, day, "<")
    if stored is None or stored.rate_date < floor:
        raise FxRateUnavailable(source, foreign, day)
    return stored


def _weekday_between(after: date, before: date) -> bool:
    """Whether a Monday to Friday lies strictly between the two days."""
    current = after + timedelta(days=1)
    while current < before:
        if current.weekday() < 5:
            return True
        current += timedelta(days=1)
    return False


def stored_rates(conn, *, source: str | None = None) -> list[FxRate]:
    sql = "SELECT * FROM money_fx_rates"
    params: tuple = ()
    if source is not None:
        sql += " WHERE source = ?"
        params = (source,)
    rows = conn.execute(sql + " ORDER BY rate_date, source, base, quote", params).fetchall()
    return [_row_rate(row) for row in rows]


def _oldest_stored(conn, source: str, base: str, quote: str) -> date | None:
    row = conn.execute(
        "SELECT min(rate_date) AS oldest FROM money_fx_rates "
        "WHERE source = ? AND base = ? AND quote = ?",
        (source, base, quote),
    ).fetchone()
    return date.fromisoformat(row["oldest"]) if row and row["oldest"] else None


def _coverage(conn, source: str, base: str, quote: str) -> tuple[date, date] | None:
    """The unbroken range of days the sync has fetched, or None before its first."""
    row = conn.execute(
        "SELECT synced_from, synced_to FROM money_fx_coverage "
        "WHERE source = ? AND base = ? AND quote = ?",
        (source, base, quote),
    ).fetchone()
    if row is None:
        return None
    return date.fromisoformat(row["synced_from"]), date.fromisoformat(row["synced_to"])


def _record_coverage(
    conn, source: str, base: str, quote: str, *,
    covered: tuple[date, date] | None, start: date, rates: list[FxRate], today: date,
) -> None:
    """Record a fetch from ``start`` to ``today``, joined to ``covered`` when they meet.

    Today's table may not be out yet, so the range ends at the newest rate the
    fetch returned. With none that recent it ends ``BACKFILL_DAYS`` ago: a day
    that old with no table never gets one.
    """
    end = max([today - timedelta(days=BACKFILL_DAYS), *(r.rate_date for r in rates)])
    if covered is not None and start <= covered[1] + timedelta(days=1):
        start, end = min(start, covered[0]), max(end, covered[1])
    conn.execute(
        "INSERT INTO money_fx_coverage (source, base, quote, synced_from, synced_to) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (source, base, quote) DO UPDATE SET "
        "synced_from = excluded.synced_from, synced_to = excluded.synced_to",
        (source, base, quote, start.isoformat(), end.isoformat()),
    )


def _sync_start(
    covered: tuple[date, date] | None, today: date, *,
    needed_from: date | None, oldest_stored: date | None, backfill_days: int | None,
) -> date:
    """The first day a sync asks for: the day after ``covered``, or earlier to fill a gap.

    The range has to reach back to the oldest posting (``needed_from``, and
    ``BACKFILL_DAYS`` more, since a posting converts at the last rate before
    it) and to the oldest stored rate, so no stored rate is followed by days
    nobody fetched. Both are held to ``MAX_CATCH_UP_DAYS``.
    """
    window = timedelta(days=BACKFILL_DAYS)
    wanted = today - window
    if needed_from is not None:
        wanted = min(wanted, needed_from - window)
    if oldest_stored is not None:
        wanted = min(wanted, oldest_stored)
    limit = today - timedelta(days=MAX_CATCH_UP_DAYS)
    wanted = max(wanted, limit)
    start = wanted
    if covered is not None and covered[0] <= wanted:
        start = max(covered[1] + timedelta(days=1), limit)
    if backfill_days is not None:
        start = min(start, today - timedelta(days=backfill_days))
    return start


@dataclass
class FxSyncResult:
    stored: list[FxRate] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        by_source: dict[str, int] = {}
        for rate in self.stored:
            by_source[rate.source] = by_source.get(rate.source, 0) + 1
        return {
            "stored": len(self.stored), "by_source": by_source,
            "conflicts": self.conflicts, "errors": self.errors,
        }


def sync_rates(
    conn, sources: dict[str, list[str]], today: date, *,
    backfill_days: int | None = None, needed_from: dict[str, date] | None = None, client=None,
) -> FxSyncResult:
    """Fetch and store what each source has published since the last sync.

    `_sync_start` says where a currency starts; ``needed_from`` is the oldest
    posting that needs each currency, and ``backfill_days`` asks for at least
    that many days back, whatever is stored. A fetch failure is logged with
    its source, currency and range, reported in ``errors`` and costs that
    currency alone. Commits after each currency, so the database is never
    locked across a request.
    """
    result = FxSyncResult()
    for source, currencies in sources.items():
        for code in currencies:
            base, quote = pair_for(source, code)
            covered = _coverage(conn, source, base, quote)
            start = _sync_start(
                covered, today, needed_from=(needed_from or {}).get(code),
                oldest_stored=_oldest_stored(conn, source, base, quote),
                backfill_days=backfill_days,
            )
            if start > today:
                continue
            try:
                rates = fetch_rates(source, [code], start, today, client=client)
            except (FxFetchError, ValueError) as exc:
                logger.warning(
                    "fx fetch failed source=%s currency=%s range=%s..%s: %s",
                    source, code, start, today, exc,
                )
                result.errors.append({
                    "source": source, "currency": code, "start": start.isoformat(),
                    "end": today.isoformat(), "error": str(exc),
                })
                continue
            inserted, conflicts = store_rates(conn, rates)
            _record_coverage(
                conn, source, base, quote, covered=covered, start=start, rates=rates, today=today,
            )
            conn.commit()
            result.stored.extend(inserted)
            result.conflicts.extend(conflicts)
    return result


# ---------------------------------------------------------------------------
# Which currencies a user needs
# ---------------------------------------------------------------------------


def cross_source(fx_sources) -> str | None:
    """The source a ledger's rates come from: NBP when named, else the ECB."""
    for source in ("NBP", "ECB"):
        if source in fx_sources:
            return source
    return None


def currencies_to_fetch(
    fx_sources, ledger_needs: list[tuple[str | None, frozenset[str]]], *,
    entity_currencies: frozenset[str] = frozenset(),
) -> dict[str, list[str]]:
    """Per source, the currencies to fetch for ledgers holding foreign ones.

    ``ledger_needs`` is each ledger's operating currency and the foreign
    currencies it holds or has an import account in. A ledger needs each of
    those and its operating currency, from one source, so every rate a ledger
    converts by names one source's tables. The source's own quote currency
    needs no fetch. ``entity_currencies`` (``pl_billing_currencies``) come
    from NBP alone, and only while ``fx_sources`` names it.
    """
    wanted: dict[str, set[str]] = {}
    source = cross_source(fx_sources)
    if source is not None:
        codes = wanted.setdefault(source, set())
        for operating, foreign in ledger_needs:
            if not foreign:
                continue
            codes |= set(foreign)
            if operating and is_iso_currency(operating):
                codes.add(operating)
    if entity_currencies and "NBP" in fx_sources:
        wanted.setdefault("NBP", set()).update(entity_currencies)
    out = {}
    for name, codes in wanted.items():
        codes.discard(QUOTE_CURRENCY[name])
        if codes:
            out[name] = sorted(codes)
    return out


def pl_billing_currencies(config, import_accounts: list[dict]) -> frozenset[str]:
    """What a ``PL`` entity needs NBP rates for: every currency its clients are
    billed in and every enabled import account's currency, PLN aside.

    Empty while no entity has the jurisdiction. A client bills in its own
    currency, else its entity's (``invoicing.resolve_currency``).
    """
    from .invoicing import resolve_currency, resolve_entity

    if config is None:
        return frozenset()
    polish = {key for key, entity in config.companies.items() if entity.jurisdiction == "PL"}
    if not polish:
        return frozenset()
    codes: set[str] = set()
    for client in config.clients.values():
        entity = resolve_entity(config, client_config=client)
        if entity.key in polish:
            codes.add(resolve_currency(entity, config, client))
    for account in import_accounts:
        if account.get("enabled", True) and account.get("currency"):
            codes.add(account["currency"])
    return frozenset(code for code in codes if code != "PLN" and is_iso_currency(code))


# ---------------------------------------------------------------------------
# The price file and the include
# ---------------------------------------------------------------------------


def _price_entry(rate: FxRate) -> str:
    return (
        f"{rate.rate_date.isoformat()} price {rate.base} {rate.rate} {rate.quote}\n"
        f'  source: "{rate.source}"\n'
        f'  ref: "{rate.ref}"'
    )


def _price_keys(text: str) -> set[tuple[str, str, str, str]]:
    return {(m[1], m[2], m[3], m[4]) for m in _PRICE_KEY_RE.finditer(text)}


def cross_rates(rates: list[FxRate], pairs) -> list[FxRate]:
    """A derived rate for each ``(base, quote)`` pair, from one source and one date.

    BQL's ``convert()`` never chains through a third currency, so a USD
    ledger holding CHF cannot convert through NBP's ``price CHF x PLN`` and
    ``price USD x PLN``. For each date on which a source published both
    sides, ``base`` in ``quote`` is the one's value in the source's home
    currency divided by the other's, rounded half-up to 6 places, written as
    ``source: "<SOURCE> cross"`` with both tables in ``ref``. A pair holding
    the source's home currency gets none: the published rate or its inverse
    serves it.
    """
    # (source, date) -> code -> (home-currency units per one code, ref)
    values: dict[tuple[str, date], dict[str, tuple[Decimal, str]]] = {}
    for rate in rates:
        if rate.source not in QUOTE_CURRENCY:
            continue
        day = values.setdefault((rate.source, rate.rate_date), {})
        if rate.source == "NBP":
            day[rate.base] = (rate.rate, rate.ref)
        else:
            day[rate.quote] = (Decimal(1) / rate.rate, rate.ref)
    wanted = sorted(set(pairs))
    derived: list[FxRate] = []
    for (source, day), codes in sorted(values.items()):
        home = QUOTE_CURRENCY[source]
        for base, quote in wanted:
            if base == quote or home in (base, quote) or base not in codes or quote not in codes:
                continue
            base_value, base_ref = codes[base]
            quote_value, quote_ref = codes[quote]
            derived.append(FxRate(
                source=f"{source} cross", base=base, quote=quote, rate_date=day,
                rate=(base_value / quote_value).quantize(CROSS_PLACES, rounding=ROUND_HALF_UP),
                ref=f"{base} {base_ref}; {quote} {quote_ref}",
            ))
    return derived


def write_price_file(folder: Path, rates: list[FxRate], *, pairs=()) -> dict:
    """Append each of ``rates`` the folder's price file does not hold yet.

    ``pairs`` are the ``(held currency, operating currency)`` pairs the
    folder's ledgers convert between, and each gets the derived rates
    `cross_rates` makes from ``rates``, written beside the published ones.
    Under the ledger folder's lock, the lock every ledger write takes, with
    the file read and appended without following a link. Returns ``written``
    (prices appended) and ``prices`` (prices the file holds now).
    """
    from .edit import _ledger_lock
    from .transactions import _append_entries_unlocked, _read_ledger_bytes

    path = Path(folder) / PRICE_FILE_NAME
    every = list(rates) + cross_rates(rates, pairs)
    with _ledger_lock(path):
        existing = _read_ledger_bytes(path)
        text = existing.decode("utf-8") if existing is not None else ""
        keys = _price_keys(text)
        entries: list[str] = []
        if existing is None:
            entries.append(_HEADER.rstrip("\n"))
        for rate in sorted(every, key=lambda r: (r.rate_date, r.source, r.base, r.quote)):
            key = (rate.rate_date.isoformat(), rate.base, rate.quote, rate.source)
            if key in keys:
                continue
            keys.add(key)
            entries.append(_price_entry(rate))
        written = len(entries) - (1 if existing is None else 0)
        if written:
            _append_entries_unlocked(path, entries)
    return {"written": written, "prices": len(keys)}


def has_include(ledger_path: Path) -> bool:
    from .transactions import _read_ledger_bytes

    data = _read_ledger_bytes(ledger_path)
    return data is not None and bool(_INCLUDE_RE.search(data.decode("utf-8", errors="replace")))


def _loaded_name(path) -> Path:
    """A file as beancount names it: absolute and normalized, links not followed.

    Beancount's "Duplicate filename parsed" compares these names, and
    ``options_map["include"]`` holds them, so the include trees compare the same way.
    """
    return Path(os.path.abspath(path))


def include_tree(ledger_path: Path) -> frozenset[Path]:
    """Every file the ledger loads, itself included, as beancount names them."""
    from .bean_guard import load_ledger

    _entries, _errors, options = load_ledger(ledger_path)
    files = {_loaded_name(name) for name in options.get("include", [])}
    files.add(_loaded_name(ledger_path))
    return frozenset(files)


def add_include(ledger_path: Path, *, includers=()) -> dict:
    """``include "fx-prices.beancount"`` appended to the ledger once.

    Under the ledger's lock, and checked: the include stays only when it adds
    no ``bean-check`` error the ledger did not have, nor one to any of
    ``includers`` (the ledgers whose include tree holds this one, which load
    the price file through it), so a ledger already failing a balance
    assertion still gets its prices. Returns ``added`` and, when refused,
    ``errors``.
    """
    from .edit import _ledger_lock, restore_snapshots
    from .ledger import run_bean_check
    from .transactions import _append_entries_unlocked, _read_ledger_bytes

    checked = [Path(ledger_path), *(Path(p) for p in includers)]
    with _ledger_lock(ledger_path):
        original = _read_ledger_bytes(ledger_path)
        if original is None:
            return {"added": False, "errors": ["the ledger file is missing"]}
        if _INCLUDE_RE.search(original.decode("utf-8", errors="replace")):
            return {"added": False}
        prices = _read_ledger_bytes(Path(ledger_path).parent / PRICE_FILE_NAME)
        if not _price_keys(prices.decode("utf-8") if prices is not None else ""):
            return {"added": False, "errors": ["the price file holds no price yet"]}
        before = {path: set(run_bean_check(path)[1]) for path in checked}
        snapshots = {Path(ledger_path): original}
        new_errors: list[str] = []
        try:
            _append_entries_unlocked(ledger_path, [INCLUDE_LINE])
            for path in checked:
                _ok, after = run_bean_check(path)
                new_errors.extend(line for line in after if line not in before[path])
        except BaseException:
            restore_snapshots(snapshots)
            raise
        if new_errors:
            restore_snapshots(snapshots)
            return {"added": False, "errors": new_errors[:5]}
    return {"added": True}


# ---------------------------------------------------------------------------
# One user's sync: what the daily job and `fx sync` run
# ---------------------------------------------------------------------------


def run_sync(
    conn, *, ledgers: list[dict], fx_sources, import_accounts: list[dict], today: date,
    backfill_days: int | None = None, entity_currencies: frozenset[str] = frozenset(),
    client=None,
) -> dict:
    """Fetch what the ledgers and ``PL`` entities need, write the price files, add the includes.

    A ledger needs rates when it holds an ISO currency other than its
    operating currency, or an enabled import account in one books into it.
    ``entity_currencies`` are fetched from NBP for issuing and the revenue
    register, and touch no ledger. The price file is written per ledger
    folder, from every stored rate, so a write that failed is made up by the
    next run.
    """
    from .ledger import posted_currencies

    by_name = {str(entry["name"]).lower(): entry for entry in ledgers}
    account_currencies: dict[str, set[str]] = {}
    for account in import_accounts:
        code = account.get("currency") or ""
        if not code or not account.get("enabled", True):
            continue
        for ledger_name in (account.get("ledgers") or {}):
            if ledger_name.lower() in by_name:
                account_currencies.setdefault(ledger_name.lower(), set()).add(code)

    needs: dict[str, tuple[Path, str | None, frozenset[str]]] = {}
    needed_from: dict[str, date] = {}
    ledger_errors: list[dict] = []
    for key, entry in by_name.items():
        path = Path(entry["path"])
        if not path.is_file():
            continue
        try:
            operating, held = posted_currencies(path)
        except Exception as exc:  # noqa: BLE001 - one unreadable ledger costs itself
            ledger_errors.append({"ledger": entry["name"], "error": f"{type(exc).__name__}: {exc}"})
            continue
        foreign = frozenset((set(held) | account_currencies.get(key, set())) - {operating})
        needs[key] = (path, operating, foreign)
        posted = [day for code, day in held.items() if code != operating]
        if posted:
            # The operating currency too: a cross rate needs both sides on one date.
            for code in foreign | {operating}:
                needed_from[code] = min(posted + [needed_from.get(code, date.max)])

    sources = currencies_to_fetch(
        fx_sources, [(op, foreign) for _p, op, foreign in needs.values()],
        entity_currencies=entity_currencies,
    )
    result = sync_rates(
        conn, sources, today, backfill_days=backfill_days, needed_from=needed_from, client=client,
    )
    out = {**result.as_dict(), "currencies": sources, "price_files": [], "includes": []}
    if ledger_errors:
        out["ledger_errors"] = ledger_errors

    source = cross_source(fx_sources)
    wanting = {key: path for key, (path, _op, foreign) in needs.items() if foreign}
    if not wanting or source is None:
        return out
    rates = stored_rates(conn, source=source)
    folders = sorted({path.parent for path in wanting.values()})
    written_folders: set[Path] = set()
    for folder in folders:
        pairs = {
            (code, operating)
            for path, operating, foreign in needs.values()
            if path.parent == folder and operating
            for code in foreign
        }
        try:
            outcome = write_price_file(folder, rates, pairs=pairs)
        except Exception as exc:  # noqa: BLE001 - retried next run; the rates are stored
            logger.warning("fx price file not written in %s", folder, exc_info=True)
            out["price_files"].append({"folder": folder.name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        out["price_files"].append({"folder": folder.name, **outcome})
        if outcome["prices"]:
            written_folders.add(folder)
    pending = {
        key: path for key, path in wanting.items()
        if path.parent in written_folders and not has_include(path)
    }
    if pending:
        _add_includes(pending, by_name, out["includes"])
    return out


def _add_includes(pending: dict[str, Path], by_name: dict[str, dict], report: list) -> None:
    """The include for each pending ledger, once per include tree.

    A ledger whose tree, or the tree of a ledger including it, already loads
    the price file is left alone: beancount refuses a file parsed twice, with
    an error on the including ledger for every reader.
    """
    trees: dict[str, frozenset[Path]] = {}
    for key, entry in by_name.items():
        path = Path(entry["path"])
        if not path.is_file():
            continue
        try:
            trees[key] = include_tree(path)
        except Exception:  # noqa: BLE001 - an unreadable ledger is its own tree
            trees[key] = frozenset({_loaded_name(path)})

    def includers(key: str) -> list[str]:
        own = _loaded_name(by_name[key]["path"])
        return [other for other, tree in trees.items() if other != key and own in tree]

    # An included ledger goes first, so the ledger including it then loads the
    # prices through it and both have them.
    for key in sorted(pending, key=lambda key: (-len(includers(key)), key)):
        path = pending[key]
        prices = _loaded_name(path.parent / PRICE_FILE_NAME)
        above = includers(key)
        if any(prices in trees.get(k, ()) for k in [key, *above]):
            continue
        try:
            outcome = add_include(path, includers=[by_name[k]["path"] for k in above])
        except Exception as exc:  # noqa: BLE001 - retried next run
            logger.warning("fx include not added to %s", path.name, exc_info=True)
            outcome = {"added": False, "errors": [f"{type(exc).__name__}: {exc}"]}
        report.append({"ledger": by_name[key]["name"], **outcome})
        if outcome.get("added"):
            for k in [key, *above]:
                trees[k] = trees[k] | {prices}
