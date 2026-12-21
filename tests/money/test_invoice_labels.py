"""Tests for money.core.invoice_labels — the fixed invoice wording and its money format."""

from __future__ import annotations

from decimal import Decimal

import pytest

from istota.money.core import invoice_labels


class TestLabels:
    def test_every_language_has_every_label(self):
        keys = set(invoice_labels.LABELS["en"])
        for language in invoice_labels.LANGUAGES:
            assert set(invoice_labels.LABELS[language]) == keys

    def test_the_languages_are_the_client_setting(self):
        from istota.money.core import vat

        assert invoice_labels.LANGUAGES == vat.INVOICE_LANGUAGES

    def test_pl_en_prints_both(self):
        labels = invoice_labels.LABELS["pl-en"]
        assert labels["invoice"] == "Faktura / Invoice"
        assert labels["sale_date"] == "Data sprzedaży / Date of supply"
        assert labels["nip"] == "NIP"

    def test_statutory_wording_keeps_the_polish_on_an_english_invoice(self):
        assert invoice_labels.LABELS["en"]["reverse_charge"] == "Odwrotne obciążenie / Reverse charge"
        assert invoice_labels.LABELS["pl"]["reverse_charge"] == "Odwrotne obciążenie"
        assert invoice_labels.LABELS["en"]["invoice"] == "Invoice"

    @pytest.mark.parametrize("code, printed", [
        ("23", "23%"), ("8", "8%"), ("5", "5%"), ("0_KR", "0%"),
        ("zw", "zw"), ("np_I", "np"), ("np_II", "np"),
    ])
    def test_rate_codes_as_printed(self, code, printed):
        assert invoice_labels.rate_label(code) == printed


class TestMoney:
    def test_pln_under_the_polish_locale(self):
        assert invoice_labels.format_amount(Decimal("5000.00"), "PLN", "pl") == "5\xa0000,00\xa0zł"
        assert invoice_labels.format_amount("5000.00", "PLN", "pl-en") == "5\xa0000,00\xa0zł"

    def test_usd_under_the_english_locale(self):
        assert invoice_labels.format_amount("5000.00", "USD", "en") == "$5,000.00"

    def test_a_rate_keeps_its_places(self):
        assert invoice_labels.format_number("4.1458", "pl") == "4,1458"
        assert invoice_labels.format_number("4.1458", "en") == "4.1458"
        assert invoice_labels.format_number("40.000000", "pl") == "40"
        assert invoice_labels.format_number("0.330000", "pl") == "0,33"
