"""Tax identity and VAT treatment for entities with a jurisdiction (only ``PL``).

Spec ``money-currencies-and-eu-invoice-content``, section 4. The checks on
tax IDs, VAT numbers, countries and PKWiU codes are the store's validators;
``determine_treatment`` and ``vat_totals`` are what issuing a Polish invoice
reads. Rate codes are Istota's names for FA(3)'s values: ``23``, ``8``,
``5``, ``0_KR``, ``zw``, ``np_I``, ``np_II``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache

from .models import ClientConfig, CompanyConfig, ServiceConfig

JURISDICTIONS = ("", "PL")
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
    "business_start": "",
}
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
) -> Treatment | None:
    """The VAT treatment of a sale by a ``PL`` seller; ``None`` for any other seller.

    First match wins: the client's own ``vat_treatment``; a Polish buyer
    (country ``PL``, or none and a valid NIP) gets ``zw`` from an exempt
    seller and the service's rate from a registered one; a business abroad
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
            rate = (service.vat_rate if service is not None else "") or DEFAULT_SERVICE_VAT_RATE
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
