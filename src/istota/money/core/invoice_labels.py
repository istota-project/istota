"""The fixed wording of an invoice issued by a ``PL`` entity, and its number format.

Spec ``money-currencies-and-eu-invoice-content``, section 5. The language is
the client's ``invoice_language``, not the user's, and the wording is legal
text, so it is a fixed table here rather than the i18n catalog, which a model
translates. ``pl-en`` prints the Polish and the English side by side. The
statutory annotations keep their Polish on an English invoice, because art.
106e ust. 1 names the words the invoice must carry.
"""

from __future__ import annotations

from decimal import Decimal

LANGUAGES = ("en", "pl", "pl-en")

_EN = {
    "invoice": "Invoice",
    "number": "Number",
    "issue_date": "Date of issue",
    "sale_date": "Date of supply",
    "sale_period": "Period of supply",
    "due": "Payment due",
    "terms": "Terms",
    "seller": "Seller",
    "buyer": "Buyer",
    "nip": "NIP",
    "vat_id": "VAT ID",
    "tax_id": "Tax ID",
    "country": "Country",
    "lp": "No.",
    "description": "Description",
    "pkwiu": "PKWiU",
    "unit": "Unit",
    "quantity": "Qty",
    "unit_price": "Unit net price",
    "discount": "Discount",
    "net": "Net amount",
    "rate": "VAT rate",
    "vat": "VAT amount",
    "gross": "Gross amount",
    "totals_by_rate": "Totals by VAT rate",
    "total": "Total",
    "amount_due": "Amount due",
    "payment": "Payment",
    "bank_account": "Bank account (IBAN)",
    "swift": "SWIFT/BIC",
    "reference": "Reference",
    "reverse_charge": "Reverse charge",
    "np_supply": "Not subject to Polish VAT, place of supply outside Poland (Art. 28b)",
    "exemption": "Basis of VAT exemption",
    "fx_rate": "NBP exchange rate {ref} of {date}: 1 {base} = {rate} PLN",
    "vat_pln": "VAT in PLN",
    "page": "Page {page} of {pages}",
}

_PL = {
    "invoice": "Faktura",
    "number": "Numer",
    "issue_date": "Data wystawienia",
    "sale_date": "Data sprzedaży",
    "sale_period": "Okres sprzedaży",
    "due": "Termin płatności",
    "terms": "Warunki płatności",
    "seller": "Sprzedawca",
    "buyer": "Nabywca",
    "nip": "NIP",
    "vat_id": "Nr VAT UE",
    "tax_id": "Nr identyfikacyjny",
    "country": "Kraj",
    "lp": "Lp.",
    "description": "Nazwa usługi",
    "pkwiu": "PKWiU",
    "unit": "J.m.",
    "quantity": "Ilość",
    "unit_price": "Cena jedn. netto",
    "discount": "Rabat",
    "net": "Wartość netto",
    "rate": "Stawka VAT",
    "vat": "Kwota VAT",
    "gross": "Wartość brutto",
    "totals_by_rate": "Podsumowanie według stawek VAT",
    "total": "Razem",
    "amount_due": "Do zapłaty",
    "payment": "Płatność",
    "bank_account": "Rachunek bankowy (IBAN)",
    "swift": "SWIFT/BIC",
    "reference": "Dotyczy",
    "reverse_charge": "Odwrotne obciążenie",
    "np_supply": "Usługa niepodlegająca opodatkowaniu w Polsce (art. 28b ustawy o VAT)",
    "exemption": "Podstawa zwolnienia z VAT",
    "fx_rate": "Kurs NBP {ref} z {date}: 1 {base} = {rate} PLN",
    "vat_pln": "VAT w PLN",
    "page": "Strona {page}/{pages}",
}

_STATUTORY = ("reverse_charge", "np_supply", "exemption")


def _both(key: str) -> str:
    if _PL[key] == _EN[key]:
        return _PL[key]
    return f"{_PL[key]} / {_EN[key]}"


LABELS: dict[str, dict[str, str]] = {
    "en": {key: (_both(key) if key in _STATUTORY else value) for key, value in _EN.items()},
    "pl": dict(_PL),
    "pl-en": {key: _both(key) for key in _EN},
}

_RATE_LABELS = {"0_KR": "0%", "zw": "zw", "np_I": "np", "np_II": "np"}

_LOCALES = {"en": "en_US", "pl": "pl_PL", "pl-en": "pl_PL"}


def labels_for(language: str) -> dict[str, str]:
    return LABELS.get(language, LABELS["en"])


def rate_label(code: str) -> str:
    """A rate code as the invoice prints it: ``23%``, ``0%``, ``zw``, ``np``."""
    return _RATE_LABELS.get(code, f"{code}%")


def locale_for(language: str) -> str:
    return _LOCALES.get(language, "en_US")


def format_amount(amount: Decimal | str, currency: str, language: str) -> str:
    """An amount in the invoice language's locale: ``5 000,00 zł``, ``$5,000.00``."""
    from babel.numbers import format_currency

    return format_currency(Decimal(amount), currency, locale=locale_for(language))


def format_number(value: Decimal | str, language: str) -> str:
    """A quantity or a rate with every place it has and no trailing zeros."""
    from babel.numbers import format_decimal

    number = Decimal(value).normalize()
    if number == number.to_integral_value():
        number = number.quantize(Decimal(1))
    return format_decimal(number, locale=locale_for(language), decimal_quantization=False)
