"""The ryczałt revenue register (ewidencja przychodów) of a ``PL`` entity.

Spec ``money-currencies-and-eu-invoice-content``, section 7. Derived from the
entity's issued invoices on every read, never stored: the revenue date moves
earlier when a payment arrives before the invoice is issued, and rates are
facts that do not change, so a read is stable. Each row converts at the NBP
table of the last working day before its revenue date (art. 11a PIT) and is
split across the ryczałt rates of its lines. Phase 3's ryczałt page and
JPK_EWP read this; the CSV keeps JPK_EWP's column order for them.
"""

from __future__ import annotations

import csv
import io
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from . import fx
from .vat import RYCZALT_RATES

MISSING_RATE_KEY = "?"
MISSING_RYCZALT_NOTE = "missing ryczałt rate"
CSV_COLUMNS = (
    "Lp", "data wpisu", "data uzyskania przychodu", "nr dowodu", "kontrahent", "waluta",
    "kwota w walucie", "kurs", "tabela NBP",
    *(f"{rate}%" for rate in RYCZALT_RATES),
    "razem", "uwagi",
)

_CENT = Decimal("0.01")


@dataclass(frozen=True)
class RegisterRow:
    lp: int                       # 1-based within the year
    revenue_date: date            # art. 14 ust. 1c / 1e PIT
    entry_date: date              # the invoice issue date
    document: str                 # invoice number
    client: str
    currency: str
    amount: Decimal               # net of VAT in the invoice currency (art. 14 ust. 1 PIT)
    rate: fx.FxRate | None        # NBP D-1 of revenue_date; None for PLN or when missing
    amount_pln: Decimal | None    # None when no NBP rate could be found
    by_rate: dict[str, Decimal] = field(default_factory=dict)  # ryczałt rate -> PLN
    note: str = ""

    @property
    def flagged(self) -> bool:
        """An unclear record: a line with no ryczałt rate, or no PLN amount."""
        return MISSING_RATE_KEY in self.by_rate or self.amount_pln is None

    def as_dict(self) -> dict:
        return {
            "lp": self.lp,
            "revenue_date": self.revenue_date.isoformat(),
            "entry_date": self.entry_date.isoformat(),
            "document": self.document,
            "client": self.client,
            "currency": self.currency,
            "amount": str(self.amount),
            "rate": self.rate.as_dict() if self.rate else None,
            "amount_pln": str(self.amount_pln) if self.amount_pln is not None else None,
            "by_rate": {key: str(value) for key, value in self.by_rate.items()},
            "note": self.note,
            "flagged": self.flagged,
        }


def revenue_date(snapshot: dict, paid_date: date | None) -> date:
    """The earliest of the sale's end, the issue date and the payment date."""
    sale = snapshot["sale"]
    candidates = [
        date.fromisoformat(sale["date"] or sale["period"][1]),
        date.fromisoformat(snapshot["issue_date"]),
    ]
    if paid_date is not None:
        candidates.append(paid_date)
    return min(candidates)


def split_by_rate(snapshot: dict, amount_pln: Decimal) -> dict[str, Decimal]:
    """``amount_pln`` across the lines' ryczałt rates in proportion to line net.

    Each share is rounded to the cent and the remainder goes on the largest,
    as ``invoicing.invoice_income_lines`` does, so the shares sum to the
    amount. A line with no rate counts under ``"?"``.
    """
    nets: dict[str, Decimal] = {}
    for line in snapshot.get("lines", []):
        key = line.get("ryczalt_rate") or MISSING_RATE_KEY
        nets[key] = nets.get(key, Decimal("0")) + Decimal(line["net"])
    total_net = sum(nets.values(), Decimal("0"))
    if not total_net:
        return {MISSING_RATE_KEY: amount_pln} if amount_pln else {}
    shares = {
        key: (amount_pln * net / total_net).quantize(_CENT, ROUND_HALF_UP)
        for key, net in nets.items()
    }
    remainder = amount_pln - sum(shares.values(), Decimal("0"))
    if remainder:
        largest = max(sorted(shares), key=lambda key: abs(shares[key]))
        shares[largest] += remainder
    return {key: value for key, value in shares.items() if value}


def register_for(
    conn, config, entity: str, year: int | None, *, fetch: bool = True, nbp: bool = True,
) -> list[RegisterRow]:
    """The register rows of ``entity``'s revenue in ``year``, in order of revenue date.

    ``None`` is every year, each numbered from 1 as its own register is.

    Rows come from the entity's invoices that are not voided and carry a
    ``PL`` snapshot; a row's year is its revenue date's. ``conn`` is the
    store's connection. ``fetch`` lets ``fx.rate_before`` fetch a rate the
    store lacks and commits after each, so the store is not locked across the
    next request; a row whose rate cannot be had carries no PLN amount and
    says so in its note. ``nbp=False`` is an install whose ``fx_sources``
    leaves NBP out: nothing is fetched, and the note says why. ``config`` names a client the snapshot does not.
    """
    pending: list[tuple[date, date, str, str, dict]] = []
    for row in conn.execute(
        "SELECT number, client, issue_date, paid_date, tax_json FROM invoices "
        "WHERE entity = ? AND status != 'voided' AND tax_json != '{}'",
        (entity,),
    ):
        snapshot = json.loads(row["tax_json"])
        if snapshot.get("jurisdiction") != "PL":
            continue
        paid = date.fromisoformat(row["paid_date"]) if row["paid_date"] else None
        when = revenue_date(snapshot, paid)
        if year is not None and when.year != year:
            continue
        client = (snapshot.get("buyer") or {}).get("name") or _client_name(config, row["client"])
        pending.append((when, date.fromisoformat(row["issue_date"]), row["number"], client, snapshot))
    pending.sort(key=lambda item: (item[0], item[1], item[2]))

    rows: list[RegisterRow] = []
    numbered: Counter[int] = Counter()
    for when, issued, number, client, snapshot in pending:
        numbered[when.year] += 1
        currency = snapshot["currency"]
        # A VAT payer's revenue excludes the VAT due; for anyone else the two are equal.
        amount = Decimal(snapshot["net_total"])
        notes: list[str] = []
        rate = None
        amount_pln: Decimal | None = amount
        if currency != "PLN":
            if fetch and nbp:
                try:
                    rate = fx.rate_before(conn, "NBP", currency, "PLN", when)
                except fx.FxRateUnavailable:
                    rate = None
                conn.commit()
            else:
                rate = _known_rate(conn, currency, when, snapshot)
            if rate is None:
                amount_pln = None
                note = f"no NBP rate for {currency} before {when.isoformat()}"
                if not nbp:
                    note += ' is stored, and fx_sources under [money] does not name "NBP"'
                notes.append(note)
            else:
                amount_pln = (amount * rate.rate).quantize(_CENT, ROUND_HALF_UP)
        by_rate = split_by_rate(snapshot, amount_pln) if amount_pln is not None else {}
        if any(not line.get("ryczalt_rate") for line in snapshot.get("lines", [])):
            notes.insert(0, MISSING_RYCZALT_NOTE)
        rows.append(RegisterRow(
            lp=numbered[when.year], revenue_date=when, entry_date=issued, document=number, client=client,
            currency=currency, amount=amount, rate=rate, amount_pln=amount_pln,
            by_rate=by_rate, note="; ".join(notes),
        ))
    return rows


def _known_rate(conn, currency: str, when: date, snapshot: dict):
    """The stored rate that is certainly the last table before ``when``, or None.

    Issuing asked NBP about the days before its own basis date, so where that
    is ``when`` the table it froze is the last one, holiday or not.
    """
    rate = fx.stored_rate_before(conn, "NBP", currency, "PLN", when)
    if rate is not None:
        return rate
    frozen = snapshot.get("fx") or {}
    stored = fx.rate_before(conn, "NBP", currency, "PLN", when, fetch=False)
    if (stored is not None and frozen.get("basis_date") == when.isoformat()
            and frozen.get("rate_date") == stored.rate_date.isoformat()):
        return stored
    return None


def _client_name(config, client_key: str) -> str:
    client = getattr(config, "clients", {}).get(client_key) if config is not None else None
    return client.name if client is not None else client_key


def register_totals(rows: list[RegisterRow]) -> dict:
    """PLN per ryczałt rate, ``"?"`` included when any line lacks one, and the total."""
    by_rate: dict[str, Decimal] = {}
    for row in rows:
        for key, value in row.by_rate.items():
            by_rate[key] = by_rate.get(key, Decimal("0")) + value
    order = [*RYCZALT_RATES, MISSING_RATE_KEY]
    return {
        "by_rate": {key: str(by_rate[key]) for key in order if key in by_rate},
        "total": str(sum(by_rate.values(), Decimal("0.00"))),
        "unconverted": sum(1 for row in rows if row.amount_pln is None),
    }


def register_entity(config, entity: str):
    """The entity's ``CompanyConfig``; ``KeyError`` when unknown, ``ValueError`` when not ``PL``."""
    company = config.companies.get(entity)
    if company is None:
        raise KeyError(entity)
    if company.jurisdiction != "PL":
        raise ValueError(f"{entity} has no Polish jurisdiction, so it keeps no revenue register")
    return company


def register_view(
    conn, config, entity: str, year: int | None, *, limit_year: int | None = None,
    fetch: bool = True, nbp: bool = True,
) -> dict:
    """The register as the CLI, the skill and the route answer it.

    The exemption limit belongs to one year: ``limit_year`` names it when
    ``year`` is ``None`` for every year, and with neither there is no status.

    Raises ``KeyError`` for an entity the config does not hold and
    ``ValueError`` for one whose jurisdiction is not ``PL``.
    """
    from .vat import exempt_limit_status

    company = register_entity(config, entity)
    rows = register_for(conn, config, entity, year, fetch=fetch, nbp=nbp)
    limit_year = year if year is not None else limit_year
    status = exempt_limit_status(conn, company, limit_year) if limit_year is not None else None
    return {
        "entity": entity,
        "entity_name": company.name,
        "year": year,
        "rates": list(RYCZALT_RATES),
        "rows": [row.as_dict() for row in rows],
        "totals": register_totals(rows),
        "exempt_limit": status.as_dict() if status is not None else None,
    }


def register_csv(rows: list[RegisterRow]) -> str:
    """The register as CSV in JPK_EWP's column order, amounts with a decimal point."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow([
            row.lp,
            row.entry_date.isoformat(),
            row.revenue_date.isoformat(),
            row.document,
            row.client,
            row.currency,
            str(row.amount),
            str(row.rate.rate) if row.rate else "",
            row.rate.ref if row.rate else "",
            *(str(row.by_rate[rate]) if rate in row.by_rate else "" for rate in RYCZALT_RATES),
            str(row.amount_pln) if row.amount_pln is not None else "",
            row.note,
        ])
    return out.getvalue()
