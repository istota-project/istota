"""Tests for money.core.vat — VAT treatment, VAT arithmetic and tax-ID checks."""

from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest

from istota.money.core import vat
from istota.money.core.models import ClientConfig, CompanyConfig, ServiceConfig

# Checksum-valid NIPs: 5260000005 (sum 82, mod 11 = 5) and 1234563218.
NIP = "5260000005"
OTHER_NIP = "1234563218"


def seller(**overrides) -> CompanyConfig:
    base = CompanyConfig(
        name="JDG", key="jdg", jurisdiction="PL", tax_id=NIP,
        vat_status="exempt_subjective",
    )
    return dataclasses.replace(base, **overrides)


def buyer(**overrides) -> ClientConfig:
    base = ClientConfig(key="alpine", name="Foundation", country="CH", tax_id="CHE-123.456.789")
    return dataclasses.replace(base, **overrides)


def service(**overrides) -> ServiceConfig:
    base = ServiceConfig(key="consulting", display_name="Consulting", rate=125.0)
    return dataclasses.replace(base, **overrides)


class TestNip:
    @pytest.mark.parametrize("value", [NIP, OTHER_NIP])
    def test_a_valid_checksum_passes(self, value):
        assert vat.valid_nip(value)

    @pytest.mark.parametrize("value", [
        "5260000000",    # checksum 5, last digit 0
        "526000000",     # nine digits
        "52600000055",   # eleven
        "526000000A",
        "",
        "1111111112",    # weights sum 45, mod 11 = 1
    ])
    def test_an_invalid_one_fails(self, value):
        assert not vat.valid_nip(value)

    def test_a_remainder_of_ten_is_never_valid(self):
        # 5 at weight 2 sums to 10, which no check digit can match.
        for last in "0123456789":
            assert not vat.valid_nip("000500000" + last)

    def test_dashes_and_spaces_normalize_away(self):
        assert vat.normalize_nip("526-000-00-05") == NIP
        assert vat.normalize_nip(" 526 000 00 05 ") == NIP


class TestVatId:
    @pytest.mark.parametrize("value", ["PL" + NIP, "DE123456789", "ATU12345678", "EL123456789",
                                       "FRXX123456789", "NL123456789B01"])
    def test_well_formed(self, value):
        assert vat.valid_vat_id(value)

    @pytest.mark.parametrize("value", ["PL5260000000", "123456789", "DE1", "de123456789",
                                       "DE 123456789", "PL526000000"])
    def test_malformed(self, value):
        # A PL number carries a NIP, so its checksum is checked too.
        assert not vat.valid_vat_id(value)


class TestCountryAndPkwiu:
    @pytest.mark.parametrize("code", ["PL", "CH", "DE", "US", "GR", "XK"])
    def test_countries(self, code):
        assert vat.valid_country(code)

    @pytest.mark.parametrize("code", ["EU", "ZZ", "UN", "pl", "POL", "", "EL"])
    def test_not_countries(self, code):
        assert not vat.valid_country(code)

    @pytest.mark.parametrize("value", ["62", "62.02", "62.02.30", "62.02.30.0", "59.11.1"])
    def test_pkwiu_shapes(self, value):
        assert vat.valid_pkwiu(value)

    @pytest.mark.parametrize("value", ["6", "62.", "62.123", "62.02.30.0.1.1", "62-02", "abc"])
    def test_pkwiu_refusals(self, value):
        assert not vat.valid_pkwiu(value)


class TestDetermineTreatment:
    def test_an_override_on_the_client_wins(self):
        t = vat.determine_treatment(seller(), buyer(vat_treatment="23"), service())
        assert t.rate_code == "23"
        assert t.vat_rate == Decimal("23")
        assert t.reverse_charge is False

    def test_an_override_of_zw_carries_the_entity_basis(self):
        t = vat.determine_treatment(
            seller(exemption_basis="art. 43 ust. 1 pkt 18"), buyer(vat_treatment="zw"), service(),
        )
        assert t.rate_code == "zw"
        assert t.exemption == "art. 43 ust. 1 pkt 18"

    def test_an_override_skips_the_eu_vat_id_refusal(self):
        t = vat.determine_treatment(seller(), buyer(country="DE", vat_treatment="np_II"), service())
        assert t.rate_code == "np_II"
        assert t.reverse_charge is True

    def test_a_polish_buyer_of_an_exempt_seller_is_zw(self):
        t = vat.determine_treatment(seller(), buyer(country="PL", tax_id=OTHER_NIP), service())
        assert t.rate_code == "zw"
        assert t.exemption == vat.DEFAULT_EXEMPTION_BASIS
        assert t.vat_rate == 0

    def test_a_buyer_with_no_country_and_a_nip_is_polish(self):
        t = vat.determine_treatment(seller(), buyer(country="", tax_id=OTHER_NIP), service())
        assert t.rate_code == "zw"

    def test_a_registered_seller_takes_the_service_rate(self):
        t = vat.determine_treatment(
            seller(vat_status="registered"), buyer(country="PL"), service(vat_rate="8"),
        )
        assert (t.rate_code, t.vat_rate) == ("8", Decimal("8"))

    def test_the_service_rate_defaults_to_23(self):
        t = vat.determine_treatment(seller(vat_status="registered"), buyer(country="PL"), service())
        assert (t.rate_code, t.vat_rate) == ("23", Decimal("23"))

    def test_a_domestic_zero_rate_is_0_kr(self):
        t = vat.determine_treatment(
            seller(vat_status="registered"), buyer(country="PL"), service(vat_rate="0"),
        )
        assert t.rate_code == "0_KR"

    def test_a_domestic_sale_needs_a_vat_status(self):
        with pytest.raises(vat.InvoiceTaxError) as exc:
            vat.determine_treatment(seller(vat_status=""), buyer(country="PL"), service())
        assert exc.value.code == "vat_status_missing"

    def test_an_eu_business_is_np_ii_with_reverse_charge(self):
        t = vat.determine_treatment(
            seller(vat_id="PL" + NIP), buyer(country="DE", vat_id="DE123456789"), service(),
        )
        assert t.rate_code == "np_II"
        assert t.reverse_charge is True
        assert t.np_basis == "art. 28b ustawy o VAT"

    def test_greece_is_gr_as_a_country(self):
        t = vat.determine_treatment(
            seller(vat_id="PL" + NIP), buyer(country="GR", vat_id="EL123456789"), service(),
        )
        assert t.rate_code == "np_II"

    def test_np_ii_without_the_buyer_vat_id_is_refused(self):
        with pytest.raises(vat.InvoiceTaxError) as exc:
            vat.determine_treatment(seller(vat_id="PL" + NIP), buyer(country="DE"), service())
        assert exc.value.code == "buyer_vat_id_missing"
        assert "VAT number" in exc.value.message

    def test_np_ii_without_the_seller_vat_id_cites_art_97(self):
        with pytest.raises(vat.InvoiceTaxError) as exc:
            vat.determine_treatment(seller(), buyer(country="DE", vat_id="DE123456789"), service())
        assert exc.value.code == "seller_vat_id_missing"
        assert "art. 97 ust. 3" in exc.value.message

    def test_a_business_outside_the_eu_is_np_i(self):
        t = vat.determine_treatment(seller(), buyer(), service())
        assert t.rate_code == "np_I"
        assert t.reverse_charge is True
        assert t.np_basis == "art. 28b ustawy o VAT"
        assert t.vat_rate == 0

    def test_a_consumer_abroad_is_refused(self):
        with pytest.raises(vat.InvoiceTaxError) as exc:
            vat.determine_treatment(seller(), buyer(is_business=False), service())
        assert exc.value.code == "consumer_abroad"
        assert exc.value.message == (
            "Set a VAT treatment on this client; consumer services abroad are not "
            "determined automatically"
        )

    def test_a_foreign_buyer_with_no_country_is_refused(self):
        with pytest.raises(vat.InvoiceTaxError) as exc:
            vat.determine_treatment(seller(), buyer(country="", tax_id="CHE-1"), service())
        assert exc.value.code == "buyer_country_missing"

    @pytest.mark.parametrize("jurisdiction", ["", "US"])
    def test_an_entity_outside_poland_has_no_treatment(self, jurisdiction):
        assert vat.determine_treatment(
            seller(jurisdiction=jurisdiction), buyer(), service(),
        ) is None

    def test_the_eu_list_has_27_members(self):
        assert len(vat.EU_MEMBER_STATES) == 27
        assert "GR" in vat.EU_MEMBER_STATES and "EL" not in vat.EU_MEMBER_STATES
        assert "PL" in vat.EU_MEMBER_STATES


class TestVatTotals:
    def test_vat_is_rounded_half_up_on_the_summed_net(self):
        # Per line, 33.33 * 23% = 7.6659 rounds to 7.67, three times 23.01;
        # on the sum, 99.99 * 23% = 22.9977 rounds to 23.00.
        groups = vat.vat_totals(
            [("23", Decimal("33.33"))] * 3, currency="PLN",
        )
        assert groups == [vat.VatGroup("23", Decimal("99.99"), Decimal("23.00"), None)]

    def test_half_a_cent_rounds_up(self):
        # 0.50 * 23% = 0.115 -> 0.12 (half up), not 0.11 (half even).
        assert vat.vat_totals([("23", Decimal("0.50"))], currency="PLN")[0].vat == Decimal("0.12")

    def test_groups_keep_first_appearance_order(self):
        groups = vat.vat_totals(
            [("8", Decimal("10.00")), ("23", Decimal("100.00")), ("8", Decimal("15.00"))],
            currency="PLN",
        )
        assert [(g.rate_code, g.net, g.vat) for g in groups] == [
            ("8", Decimal("25.00"), Decimal("2.00")),
            ("23", Decimal("100.00"), Decimal("23.00")),
        ]

    @pytest.mark.parametrize("code", ["zw", "np_I", "np_II", "0_KR"])
    def test_untaxed_codes_have_zero_vat(self, code):
        group = vat.vat_totals([(code, Decimal("5000.00"))], currency="USD")[0]
        assert group.vat == Decimal("0.00")
        assert group.vat_pln is None

    def test_vat_pln_is_the_group_vat_at_the_rate(self):
        # 1000 EUR at 23% = 230.00 EUR; at 4.2563 PLN/EUR = 978.949 -> 978.95.
        group = vat.vat_totals(
            [("23", Decimal("1000.00"))], currency="EUR", fx_rate=Decimal("4.2563"),
        )[0]
        assert group.vat == Decimal("230.00")
        assert group.vat_pln == Decimal("978.95")

    def test_vat_pln_is_null_in_pln(self):
        group = vat.vat_totals([("23", Decimal("1000.00"))], currency="PLN", fx_rate=Decimal("4"))[0]
        assert group.vat_pln is None

    def test_foreign_vat_without_a_rate_raises(self):
        with pytest.raises(ValueError):
            vat.vat_totals([("23", Decimal("1000.00"))], currency="EUR")


class TestFieldDefaults:
    def test_the_dataclass_defaults_are_the_listed_ones(self):
        company = CompanyConfig(name="x")
        client = ClientConfig(key="c", name="c")
        svc = ServiceConfig(key="s", display_name="s", rate=0)
        for obj, defaults in ((company, vat.ENTITY_TAX_FIELDS), (client, vat.CLIENT_TAX_FIELDS),
                              (svc, vat.SERVICE_TAX_FIELDS)):
            assert {name: getattr(obj, name) for name in defaults} == defaults

    def test_the_entity_form_shows_the_same_defaults(self):
        """vat.py is authoritative; vatOptions.ts repeats two defaults as placeholders."""
        from pathlib import Path

        options = (Path(__file__).resolve().parents[2]
                   / "web" / "src" / "lib" / "money" / "vatOptions.ts").read_text()
        assert f"DEFAULT_VAT_ACCOUNT = '{vat.DEFAULT_VAT_ACCOUNT}';" in options
        assert f"DEFAULT_EXEMPTION_BASIS = '{vat.DEFAULT_EXEMPTION_BASIS}';" in options

    @pytest.mark.parametrize("svc_type,unit", [("hours", "h"), ("days", "d"), ("flat", "szt."),
                                               ("other", "szt.")])
    def test_a_service_unit_follows_its_type(self, svc_type, unit):
        assert vat.service_unit(service(type=svc_type)) == unit
        assert vat.service_unit(service(type=svc_type, unit="m2")) == "m2"
