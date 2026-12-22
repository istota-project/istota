"""Tax identity and VAT treatment for entities (only ``PL`` has tax rules).

Spec ``money-currencies-and-eu-invoice-content``, section 4. The checks on
tax IDs, VAT numbers, countries and PKWiU codes are the store's validators;
``determine_treatment`` and ``vat_totals`` feed ``build_tax_snapshot``, the
tax content a Polish invoice is issued with (section 3). Rate codes are Istota's names for FA(3)'s values: ``23``, ``8``,
``5``, ``0_KR``, ``zw``, ``np_I``, ``np_II``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from pathlib import Path

from .models import ClientConfig, CompanyConfig, InvoicingConfig, ServiceConfig, WorkEntry

# ``US`` and ``""`` (none chosen) both issue the plain invoice, with no tax content.
JURISDICTIONS = ("", "US", "PL")
VAT_STATUSES = ("", "registered", "exempt_subjective")
DEFAULT_EXEMPTION_BASIS = "art. 113 ust. 1 ustawy o VAT"
NP_BASIS = "art. 28b ustawy o VAT"
INVOICE_LANGUAGES = ("en", "pl", "pl-en")
RATE_CODES = ("23", "8", "5", "0_KR", "zw", "np_I", "np_II")
SERVICE_VAT_RATES = ("23", "8", "5", "0")
DEFAULT_SERVICE_VAT_RATE = "23"
RYCZALT_RATES = ("17", "15", "14", "12.5", "12", "10", "8.5", "5.5", "3")
UNIT_MAX_CHARS = 16

# Greece is GR as a country and EL only in VAT numbers.
EU_MEMBER_STATES = frozenset({
    "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR", "GR", "HR", "HU",
    "IE", "IT", "LT", "LU", "LV", "MT", "NL", "PL", "PT", "RO", "SE", "SI", "SK",
})

# The defaults of the fields section 4 adds, in the dataclasses, the store's
# columns and the TOML export (which omits a field at its default).
ENTITY_TAX_FIELDS: dict = {
    "jurisdiction": "", "tax_id": "", "vat_id": "", "vat_status": "",
    "exemption_basis": "", "number_pattern": "", "bank_iban": "", "bank_swift": "",
    "business_start": "", "vat_account": "",
}
DEFAULT_VAT_ACCOUNT = "Liabilities:VAT:Payable"
CLIENT_TAX_FIELDS: dict = {
    "country": "", "tax_id": "", "vat_id": "", "is_business": True, "currency": "",
    "vat_treatment": "", "invoice_language": "en",
}
SERVICE_TAX_FIELDS: dict = {"vat_rate": "", "unit": "", "pkwiu": "", "ryczalt_rate": ""}

_RATE_PERCENT = {
    "23": Decimal("23"), "8": Decimal("8"), "5": Decimal("5"), "0_KR": Decimal("0"),
    "zw": Decimal("0"), "np_I": Decimal("0"), "np_II": Decimal("0"),
}
_SERVICE_RATE_CODE = {"23": "23", "8": "8", "5": "5", "0": "0_KR"}
_UNIT_BY_TYPE = {"hours": "h", "days": "d"}

_NIP_WEIGHTS = (6, 5, 7, 2, 3, 4, 5, 6, 7)
_NIP_SEPARATORS = re.compile(r"[\s-]")
# VIES: a two-letter prefix, then 2 to 12 letters, digits or + * characters.
_VAT_ID_RE = re.compile(r"^[A-Z]{2}[0-9A-Z+*]{2,12}$")
_PKWIU_RE = re.compile(r"^\d{2}(\.\d{1,2}){0,3}(\.\d)?$")
# Babel's region codes that are not countries.
_NOT_COUNTRIES = frozenset({"EU", "EZ", "QO", "UN", "XA", "XB", "ZZ"})


# ---------------------------------------------------------------------------
# Identifiers
# ---------------------------------------------------------------------------


def normalize_nip(value: str) -> str:
    """A NIP as typed with its dashes and spaces taken out."""
    return _NIP_SEPARATORS.sub("", value)


def valid_nip(value: str) -> bool:
    """Ten digits whose weighted sum mod 11 is the last one (a remainder of 10 never is)."""
    if len(value) != 10 or not value.isascii() or not value.isdigit():
        return False
    total = sum(int(digit) * weight for digit, weight in zip(value, _NIP_WEIGHTS))
    return total % 11 == int(value[9])


def valid_vat_id(value: str) -> bool:
    """A VAT number's shape; a Polish one (VAT-UE) must carry a valid NIP."""
    if not _VAT_ID_RE.match(value):
        return False
    if value.startswith("PL"):
        return valid_nip(value[2:])
    return True


@lru_cache(maxsize=1)
def _countries() -> frozenset[str]:
    from babel import Locale

    return frozenset(
        code for code in Locale("en").territories
        if len(code) == 2 and code.isalpha() and code not in _NOT_COUNTRIES
    )


def valid_country(value: str) -> bool:
    """An ISO 3166 alpha-2 code, upper case, that babel names as a territory."""
    return value in _countries()


def valid_pkwiu(value: str) -> bool:
    return bool(_PKWIU_RE.match(value))


def tax_text(value):
    """A TOML number written for a text field (``tax_id = 5260000005``, ``ryczalt_rate = 12``)
    as the text it means; anything else is left for the validator."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return format(value, "g")
    return value


def fields_from_dict(defaults: dict, raw: dict) -> dict:
    """The section-4 fields of a TOML table, a number written for a text field as text."""
    return {name: tax_text(raw.get(name, default)) for name, default in defaults.items()}


def service_unit(service: ServiceConfig) -> str:
    """The unit printed on a line: the service's own, else ``h``, ``d`` or ``szt.`` by type."""
    return service.unit or _UNIT_BY_TYPE.get(service.type, "szt.")


# ---------------------------------------------------------------------------
# Treatment
# ---------------------------------------------------------------------------


class InvoiceTaxError(Exception):
    """An invoice that cannot be issued as it stands; ``code`` is stable, ``message`` is for people."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Treatment:
    rate_code: str
    vat_rate: Decimal          # percent
    reverse_charge: bool = False
    exemption: str | None = None   # the basis printed on a ``zw`` line
    np_basis: str | None = None    # the basis printed on an ``np_*`` line


def _treatment(code: str, seller: CompanyConfig, buyer: ClientConfig) -> Treatment:
    if code == "zw":
        return Treatment(code, _RATE_PERCENT[code],
                         exemption=seller.exemption_basis or DEFAULT_EXEMPTION_BASIS)
    if code in ("np_I", "np_II"):
        return Treatment(code, _RATE_PERCENT[code], reverse_charge=buyer.is_business,
                         np_basis=NP_BASIS)
    return Treatment(code, _RATE_PERCENT[code])


def _buyer_is_polish(buyer: ClientConfig) -> bool:
    if buyer.country:
        return buyer.country == "PL"
    return valid_nip(normalize_nip(buyer.tax_id))


def determine_treatment(
    seller: CompanyConfig, buyer: ClientConfig, service: ServiceConfig | None,
    *, vat_rate: str = "",
) -> Treatment | None:
    """The VAT treatment of a sale by a ``PL`` seller; ``None`` for any other seller.

    First match wins: the client's own ``vat_treatment``; a Polish buyer
    (country ``PL``, or none and a valid NIP) gets ``zw`` from an exempt
    seller and, from a registered one, ``vat_rate`` (a manual line's), else
    the service's rate, else 23%; a business abroad
    gets ``np_II`` in the EU (both VAT numbers required) and ``np_I`` outside
    it, both with reverse charge; a consumer abroad is refused.
    """
    if seller.jurisdiction != "PL":
        return None
    if buyer.vat_treatment:
        return _treatment(buyer.vat_treatment, seller, buyer)
    if _buyer_is_polish(buyer):
        if seller.vat_status == "exempt_subjective":
            return _treatment("zw", seller, buyer)
        if seller.vat_status == "registered":
            rate = (
                vat_rate or (service.vat_rate if service is not None else "")
                or DEFAULT_SERVICE_VAT_RATE
            )
            return _treatment(_SERVICE_RATE_CODE[rate], seller, buyer)
        raise InvoiceTaxError(
            "vat_status_missing",
            "Set this entity's VAT status (registered or exempt) before invoicing a Polish client",
        )
    if not buyer.country:
        raise InvoiceTaxError(
            "buyer_country_missing",
            "Set this client's country; the VAT treatment depends on where the buyer is",
        )
    if not buyer.is_business:
        raise InvoiceTaxError(
            "consumer_abroad",
            "Set a VAT treatment on this client; consumer services abroad are not "
            "determined automatically",
        )
    if buyer.country in EU_MEMBER_STATES:
        if not seller.vat_id:
            raise InvoiceTaxError(
                "seller_vat_id_missing",
                "Set this entity's VAT-UE number: services to a business in another EU "
                "country need VAT-UE registration (art. 97 ust. 3 ustawy o VAT)",
            )
        if not buyer.vat_id:
            raise InvoiceTaxError(
                "buyer_vat_id_missing",
                "Set this client's VAT number: a reverse-charge invoice to a business in "
                "another EU country must carry it",
            )
        return _treatment("np_II", seller, buyer)
    return _treatment("np_I", seller, buyer)


# ---------------------------------------------------------------------------
# VAT arithmetic
# ---------------------------------------------------------------------------


_CENT = Decimal("0.01")


@dataclass(frozen=True)
class VatGroup:
    rate_code: str
    net: Decimal
    vat: Decimal
    vat_pln: Decimal | None


def vat_totals(
    lines: list[tuple[str, Decimal]], *, currency: str, fx_rate: Decimal | None = None,
) -> list[VatGroup]:
    """VAT per rate group, in the order each code first appears.

    VAT is the group's summed net times its rate, rounded half up to the
    cent, never a sum of per-line roundings (FA(3) totals by rate). A group
    with VAT in a currency other than PLN also carries ``vat_pln``, the VAT
    times ``fx_rate`` (PLN per unit) rounded the same way, and needs one.
    """
    nets: dict[str, Decimal] = {}
    for code, net in lines:
        nets[code] = nets.get(code, Decimal("0")) + net
    groups = []
    for code, net in nets.items():
        vat = (net * _RATE_PERCENT[code] / 100).quantize(_CENT, ROUND_HALF_UP)
        vat_pln = None
        if currency != "PLN" and vat > 0:
            if fx_rate is None:
                raise ValueError(f"VAT in {currency} needs the NBP rate to state it in PLN")
            vat_pln = (vat * fx_rate).quantize(_CENT, ROUND_HALF_UP)
        groups.append(VatGroup(code, net.quantize(_CENT), vat, vat_pln))
    return groups


# ---------------------------------------------------------------------------
# The tax snapshot
# ---------------------------------------------------------------------------


SNAPSHOT_VERSION = 1
MANUAL_LINE_UNIT = "szt."
_QUANTITY = Decimal("0.000001")


def _cents(value: float) -> str:
    return str(Decimal(str(round(value, 6))).quantize(_CENT, ROUND_HALF_UP))


def _quantity(value: float) -> str:
    return str(Decimal(str(round(value, 6))).quantize(_QUANTITY, ROUND_HALF_UP))


def _sale_end(sale: dict) -> date:
    return date.fromisoformat(sale["date"] or sale["period"][1])


def build_tax_snapshot(
    config: InvoicingConfig,
    entity: CompanyConfig,
    client: ClientConfig,
    entries: list[WorkEntry],
    issue_date: date,
    sale: dict,
    *,
    currency: str,
    conn,
    line_overrides: dict[str, dict] | None = None,
    exempt_pending: dict[int, Decimal] | None = None,
    fetch: bool = True,
    nbp: bool = True,
) -> dict:
    """The tax content of an invoice, frozen at issue into ``invoices.tax_json``.

    ``{}`` for an entity without a jurisdiction. ``entries`` are in the order
    the invoice lists them; each bills as the invoice line does (``line_cents``),
    so the snapshot's net is the printed lines. ``sale`` is
    ``{"date", "period"}``, one of them set. ``line_overrides`` holds what was
    entered on a manual line (``unit``, ``pkwiu``, ``ryczalt_rate``), by
    entry uid. ``conn`` is the store's connection, for the NBP rate and the
    invoices already issued. ``exempt_pending`` is the PLN of ``zw`` sales the
    same run issues before this invoice, by tax year. ``fetch=False`` is the
    generate preview, which reads stored NBP rates only and writes nothing: a
    rate issuing will still have to fetch is ``rate_pending`` in its snapshot,
    not a refusal. ``nbp=False`` is an install whose ``[money] fx_sources``
    leaves NBP out: nothing is requested, and a rate the store cannot vouch
    for is refused in the preview too.

    Raises :class:`InvoiceTaxError` for an invoice that cannot be issued:
    the treatment's refusals, a missing NIP, work dated after the issue (an
    advance invoice), no NBP rate, ``zw`` sales past the year's exemption
    limit, and VAT charged by an entity not registered for it.
    """
    from . import fx
    from .invoicing import entry_line_item, manual_line_item

    if entity.jurisdiction != "PL":
        return {}
    if not entity.tax_id:
        raise InvoiceTaxError(
            "seller_tax_id_missing",
            "Set this entity's NIP: an invoice must carry the seller's tax number",
        )
    if _buyer_is_polish(client) and client.is_business and not client.tax_id:
        raise InvoiceTaxError(
            "buyer_tax_id_missing",
            "Set this client's NIP: an invoice to a Polish business must carry it",
        )
    sale_end = _sale_end(sale)
    if sale_end > issue_date:
        raise InvoiceTaxError(
            "advance_invoice",
            "Advance invoices are not supported yet: work on this invoice is dated after "
            "the issue date",
        )

    overrides = line_overrides or {}
    lines: list[dict] = []
    treatments: list[Treatment] = []
    for entry in entries:
        line_vat_rate = ""
        if entry.service == "_manual":
            service = None
            item = manual_line_item(entry)
            entered = overrides.get(entry.uid, {})
            unit = entered.get("unit") or MANUAL_LINE_UNIT
            pkwiu = entered.get("pkwiu", "")
            ryczalt_rate = entered.get("ryczalt_rate", "")
            line_vat_rate = entered.get("vat_rate", "")
        else:
            service = config.services.get(entry.service)
            if service is None:
                continue
            item = entry_line_item(entry, service)
            unit, pkwiu, ryczalt_rate = service_unit(service), service.pkwiu, service.ryczalt_rate
        treatment = determine_treatment(entity, client, service, vat_rate=line_vat_rate)
        treatments.append(treatment)
        lines.append({
            "n": len(lines) + 1,
            "description": item.display_name,
            "detail": item.description,
            "unit": unit,
            "quantity": _quantity(item.quantity),
            "unit_price": _cents(item.rate),
            "discount": _cents(item.discount),
            "net": _cents(item.amount),
            "rate_code": treatment.rate_code,
            "pkwiu": pkwiu,
            "ryczalt_rate": ryczalt_rate,
            "service": service.key if service is not None else "",
        })
    # A client's own treatment comes before the seller's status in determine_treatment.
    if entity.vat_status != "registered" and any(t.vat_rate > 0 for t in treatments):
        raise InvoiceTaxError(
            "vat_charged_not_registered",
            "Only an entity registered for VAT can charge it: set the entity's VAT status "
            "to registered, or change this client's VAT treatment",
        )

    fx_block = None
    fx_rate = None
    rate_pending = False
    if currency != "PLN":
        basis = min(issue_date, sale_end)
        rate = fx.stored_rate_before(conn, "NBP", currency, "PLN", basis)
        if rate is None and not nbp:
            days = min((issue_date - basis).days + fx.BACKFILL_DAYS, 366)
            raise InvoiceTaxError(
                "fx_rate_unavailable",
                f"The NBP {currency} rate this invoice needs, the last one before "
                f"{basis.isoformat()}, is not stored, and this installation does not fetch "
                "NBP rates. An administrator can add \"NBP\" to fx_sources under [money] in "
                "the configuration; issuing then fetches the rate, and 'istota money fx sync "
                f"--backfill-days {days}' stores it beforehand",
            )
        if rate is None:
            rate_pending = not fetch
            try:
                rate = fx.rate_before(conn, "NBP", currency, "PLN", basis, fetch=fetch)
            except fx.FxRateUnavailable as exc:
                raise InvoiceTaxError("fx_rate_unavailable", str(exc)) from exc
        if rate is not None:
            fx_rate = rate.rate
            fx_block = {**rate.as_dict(), "basis_date": basis.isoformat()}
        else:
            # A preview shows no PLN amount, so nothing reads the VAT this gives.
            fx_rate = Decimal("0")

    groups = vat_totals(
        [(line["rate_code"], Decimal(line["net"])) for line in lines],
        currency=currency, fx_rate=fx_rate,
    )
    net_total = sum((g.net for g in groups), Decimal("0.00"))
    vat_total = sum((g.vat for g in groups), Decimal("0.00"))
    exemption = next((t.exemption for t in treatments if t.exemption), None)
    np_basis = next((t.np_basis for t in treatments if t.np_basis), None)

    exempt = entity.vat_status == "exempt_subjective"
    snapshot = {
        "version": SNAPSHOT_VERSION,
        "jurisdiction": entity.jurisdiction,
        "language": client.invoice_language or "en",
        "seller": {
            "name": entity.name,
            "address": entity.address,
            "country": entity.jurisdiction,
            "nip": entity.tax_id,
            "vat_id": entity.vat_id,
            "vat_status": entity.vat_status,
            "exemption_basis": (entity.exemption_basis or DEFAULT_EXEMPTION_BASIS)
            if exempt else entity.exemption_basis,
            "bank_iban": entity.bank_iban,
            "bank_swift": entity.bank_swift,
        },
        "buyer": {
            "name": client.name,
            "address": client.address,
            "country": client.country,
            "tax_id": client.tax_id,
            "vat_id": client.vat_id,
            "is_business": client.is_business,
        },
        "issue_date": issue_date.isoformat(),
        "sale": {"date": sale["date"], "period": sale["period"]},
        "currency": currency,
        "lines": lines,
        "totals": [
            {"rate_code": g.rate_code, "net": str(g.net), "vat": str(g.vat),
             "vat_pln": str(g.vat_pln) if g.vat_pln is not None else None}
            for g in groups
        ],
        "net_total": str(net_total),
        "vat_total": str(vat_total),
        "gross_total": str(net_total + vat_total),
        "annotations": {
            "reverse_charge": any(t.reverse_charge for t in treatments),
            "exemption": exemption,
            "np_basis": np_basis,
        },
        "fx": fx_block,
    }
    if rate_pending:
        snapshot["rate_pending"] = True
    check_exempt_limit(conn, entity, snapshot, pending=exempt_pending)
    return snapshot


# ---------------------------------------------------------------------------
# The exemption limit (art. 113)
# ---------------------------------------------------------------------------


LIMITS_PATH = Path(__file__).resolve().parent.parent / "data" / "pl_vat_limits.json"
LIMIT_WARN_SHARE = Decimal("0.8")


@lru_cache(maxsize=1)
def vat_limits() -> dict[int, dict]:
    """The art. 113 limit by year from ``data/pl_vat_limits.json``, the limit a ``Decimal``."""
    raw = json.loads(LIMITS_PATH.read_text(encoding="utf-8"))
    return {
        int(year): {"limit": Decimal(entry["limit"]), "source": entry["source"],
                    "checked": entry["checked"]}
        for year, entry in raw.items()
    }


@dataclass(frozen=True)
class ExemptLimitStatus:
    """How much of a year's exemption limit an exempt ``PL`` entity has used, in PLN.

    ``used`` is the issued invoices, ``pending`` what the caller is about to
    issue. ``limit_year`` is the year the limit was read from, another year
    than ``year`` (``fallback``) when the data file has none for it.
    """
    entity: str
    year: int
    limit: Decimal
    full_limit: Decimal
    prorated: bool
    used: Decimal
    pending: Decimal
    limit_year: int
    source: str
    checked: str

    @property
    def fallback(self) -> bool:
        return self.limit_year != self.year

    @property
    def total(self) -> Decimal:
        return self.used + self.pending

    @property
    def share(self) -> Decimal:
        if self.limit <= 0:
            return Decimal("1") if self.total > 0 else Decimal("0")
        return self.total / self.limit

    @property
    def level(self) -> str:
        """``over`` past the limit, ``warning`` from 80% of it, else ``ok``."""
        if self.total > self.limit:
            return "over"
        if self.share >= LIMIT_WARN_SHARE:
            return "warning"
        return "ok"

    def as_dict(self) -> dict:
        return {
            "entity": self.entity, "year": self.year, "limit": str(self.limit),
            "full_limit": str(self.full_limit), "prorated": self.prorated,
            "used": str(self.used), "pending": str(self.pending), "total": str(self.total),
            "percent": str((self.share * 100).quantize(Decimal("0.1"), ROUND_HALF_UP)),
            "level": self.level, "limit_year": self.limit_year, "fallback": self.fallback,
            "source": self.source, "checked": self.checked,
        }


def snapshot_tax_year(snapshot: dict) -> int:
    """The year a snapshot's sale counts in: the year its sale ends (the VAT tax point)."""
    return _sale_end(snapshot["sale"]).year


def exempt_net_pln(snapshot: dict) -> Decimal:
    """The PLN net of a snapshot's ``zw`` lines, at the snapshot's own NBP rate.

    Zero for a preview's snapshot whose rate is not stored yet: issuing checks
    the limit with the rate it fetches.
    """
    net = sum(
        (Decimal(group["net"]) for group in snapshot.get("totals", [])
         if group.get("rate_code") == "zw"),
        Decimal("0"),
    )
    if not net or snapshot.get("currency") == "PLN":
        return net.quantize(_CENT)
    fx_block = snapshot.get("fx")
    if not fx_block and snapshot.get("rate_pending"):
        return Decimal("0.00")
    if not fx_block:
        raise ValueError("a snapshot in a foreign currency carries no NBP rate")
    return (net * Decimal(fx_block["rate"])).quantize(_CENT, ROUND_HALF_UP)


def _year_limit(year: int) -> tuple[int, dict]:
    limits = vat_limits()
    if year in limits:
        return year, limits[year]
    earlier = [y for y in limits if y < year]
    chosen = max(earlier) if earlier else min(limits)
    return chosen, limits[chosen]


def _prorated(limit: Decimal, business_start: str, year: int) -> Decimal | None:
    """The first year's limit in proportion to its days of business (art. 113 ust. 9)."""
    try:
        start = date.fromisoformat(business_start)
    except (TypeError, ValueError):
        return None
    if start.year != year or start == date(year, 1, 1):
        return None
    days_in_year = (date(year + 1, 1, 1) - date(year, 1, 1)).days
    days = (date(year + 1, 1, 1) - start).days
    return (limit * days / days_in_year).quantize(_CENT, ROUND_HALF_UP)


def exempt_limit_status(
    conn, entity: CompanyConfig, year: int, *, pending: Decimal = Decimal("0"),
) -> ExemptLimitStatus | None:
    """The year's exemption limit and what an exempt ``PL`` entity has used of it.

    ``None`` for any other entity. Counts the ``zw`` lines (a Polish place of
    supply) of the entity's invoices that are not voided and whose sale ends
    in ``year``, in PLN at each invoice's frozen rate. The limit is pro rata
    by days in the year of ``business_start``.
    """
    if entity.jurisdiction != "PL" or entity.vat_status != "exempt_subjective":
        return None
    used = Decimal("0")
    for row in conn.execute(
        "SELECT tax_json FROM invoices WHERE entity = ? AND status != 'voided' "
        "AND tax_json != '{}'",
        (entity.key,),
    ):
        snapshot = json.loads(row["tax_json"])
        if snapshot.get("jurisdiction") != "PL" or snapshot_tax_year(snapshot) != year:
            continue
        used += exempt_net_pln(snapshot)
    limit_year, entry = _year_limit(year)
    full = entry["limit"]
    prorated = _prorated(full, entity.business_start, year)
    return ExemptLimitStatus(
        entity=entity.key, year=year, limit=prorated if prorated is not None else full,
        full_limit=full, prorated=prorated is not None, used=used.quantize(_CENT),
        pending=pending.quantize(_CENT), limit_year=limit_year, source=entry["source"],
        checked=entry["checked"],
    )


def check_exempt_limit(
    conn, entity: CompanyConfig, snapshot: dict, *, pending: dict[int, Decimal] | None = None,
) -> None:
    """Refuse an invoice whose ``zw`` lines would take the entity past its limit.

    ``pending`` holds, by tax year, what the same run issues before this
    invoice. Raises :class:`InvoiceTaxError` (``exempt_limit_exceeded``): the
    law taxes the transaction that crosses the limit, so it is never issued
    as exempt.
    """
    amount = exempt_net_pln(snapshot)
    if not amount:
        return
    year = snapshot_tax_year(snapshot)
    earlier = (pending or {}).get(year, Decimal("0"))
    status = exempt_limit_status(conn, entity, year, pending=earlier + amount)
    if status is not None and status.level == "over":
        raise InvoiceTaxError(
            "exempt_limit_exceeded",
            f"This invoice would take exempt sales in {year} to {status.total} PLN, past "
            f"the {status.limit} PLN limit of art. 113 ust. 1 ustawy o VAT. The exemption "
            "ends at this transaction: switch the entity's VAT status to registered before "
            "issuing it",
        )
