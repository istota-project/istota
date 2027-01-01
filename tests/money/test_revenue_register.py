"""The ryczałt revenue register and the VAT exemption limit (spec
`money-currencies-and-eu-invoice-content`, Stage 9).

Invoices are inserted straight into `invoices` with a hand-built snapshot,
and NBP rates straight into `money_fx_rates`; nothing touches the network.
Names and tax numbers are fabricated.
"""

from __future__ import annotations

import csv
import dataclasses
import io
import json
from datetime import date
from decimal import Decimal

import pytest

from istota.money.core import fx, vat
from istota.money.core import revenue_register as register
from istota.money.core.models import ClientConfig, CompanyConfig, InvoicingConfig, ServiceConfig, WorkEntry

# Fabricated, checksum-valid NIPs.
_SELLER_NIP = "5260000005"
_BUYER_NIP = "1111111111"


def _entity(**overrides) -> CompanyConfig:
    base = CompanyConfig(
        name="Jan Testowy Consulting", key="jdg", currency="PLN", jurisdiction="PL",
        tax_id=_SELLER_NIP, vat_status="exempt_subjective",
    )
    return dataclasses.replace(base, **overrides)


def _config(entity=None) -> InvoicingConfig:
    entity = entity or _entity()
    domestic = ClientConfig(
        key="krak", name="Krakowska Pracownia sp. z o.o.", country="PL", tax_id=_BUYER_NIP,
        currency="PLN", entity="jdg",
    )
    abroad = ClientConfig(
        key="alpine", name="Alpine Research Foundation", country="CH",
        tax_id="CHE-100.200.300", currency="USD", entity="jdg",
    )
    return InvoicingConfig(
        accounting_path="", invoice_output="invoices", next_invoice_number=1,
        company=entity, companies={"jdg": entity}, default_entity="jdg",
        clients={"krak": domestic, "alpine": abroad},
        services={
            "consulting": ServiceConfig(key="consulting", display_name="Consulting", rate=100,
                                        unit="h", ryczalt_rate="12"),
            "film": ServiceConfig(key="film", display_name="Film work", rate=100, unit="h",
                                  ryczalt_rate="8.5"),
        },
    )


@pytest.fixture
def conn(tmp_path):
    from istota.money import db

    path = tmp_path / "money.db"
    db.init_db(path)
    with db.get_db(path) as c:
        yield c


def _rates(conn, rows):
    fx.store_rates(conn, [
        fx.FxRate("NBP", base, "PLN", day, Decimal(rate), ref) for base, day, rate, ref in rows
    ])


def _snapshot(*, currency="PLN", issue="2027-07-31", sale_date=None,
              period=("2027-07-01", "2027-07-31"), lines=None, rate_code="np_I",
              buyer="Alpine Research Foundation", fx_rate=None):
    lines = lines or [{"net": "1000.00", "ryczalt_rate": "12"}]
    full_lines = [
        {"n": i + 1, "description": "Work", "unit": "h", "quantity": "1.000000",
         "unit_price": line["net"], "discount": "0.00", "net": line["net"],
         "rate_code": rate_code, "pkwiu": "", "ryczalt_rate": line["ryczalt_rate"], "service": ""}
        for i, line in enumerate(lines)
    ]
    net = sum((Decimal(line["net"]) for line in lines), Decimal("0.00"))
    return {
        "version": 1, "jurisdiction": "PL", "language": "en",
        "seller": {"name": "Jan Testowy Consulting", "nip": _SELLER_NIP},
        "buyer": {"name": buyer},
        "issue_date": issue,
        "sale": {"date": sale_date, "period": None if sale_date else list(period)},
        "currency": currency, "lines": full_lines,
        "totals": [{"rate_code": rate_code, "net": str(net), "vat": "0.00", "vat_pln": None}],
        "net_total": str(net), "vat_total": "0.00", "gross_total": str(net),
        "annotations": {}, "fx": (
            {"source": "NBP", "base": currency, "quote": "PLN", "rate": fx_rate,
             "rate_date": issue, "ref": "1/A/NBP/2027", "basis_date": issue}
            if fx_rate else None
        ),
    }


def _invoice(conn, number, snapshot, *, status="open", paid_date=None, entity="jdg",
             client="alpine"):
    conn.execute(
        "INSERT INTO invoices (number, client, entity, issue_date, total, status, paid_date, "
        "created_at, currency, tax_json) VALUES (?, ?, ?, ?, ?, ?, ?, '2027-01-01', ?, ?)",
        (number, client, entity, snapshot["issue_date"], float(snapshot["gross_total"]),
         status, paid_date, snapshot["currency"], json.dumps(snapshot)),
    )


class TestRevenueDate:
    def test_a_sale_date_earlier_than_the_issue_is_the_revenue_date(self):
        snap = _snapshot(sale_date="2027-07-28", issue="2027-07-31")
        assert register.revenue_date(snap, None) == date(2027, 7, 28)

    def test_a_period_counts_at_its_end(self):
        snap = _snapshot(period=("2027-06-01", "2027-06-30"), issue="2027-07-02")
        assert register.revenue_date(snap, None) == date(2027, 6, 30)

    def test_a_prepayment_moves_the_revenue_date_to_the_payment(self):
        snap = _snapshot(period=("2027-07-01", "2027-07-31"), issue="2027-07-31")
        assert register.revenue_date(snap, date(2027, 7, 20)) == date(2027, 7, 20)


class TestRegister:
    def test_fetched_rates_are_committed_before_the_next_request(self, conn, tmp_path, monkeypatch):
        """ISSUE-1347: the write lock was held across every later row's request."""
        import sqlite3

        def fetch(source, currencies, start, end, *, client=None):
            other = sqlite3.connect(tmp_path / "money.db", timeout=0)
            other.execute("BEGIN IMMEDIATE")
            other.close()
            return [fx.FxRate("NBP", currencies[0], "PLN", end, Decimal("4.0"), "1/A/NBP/2027")]

        monkeypatch.setattr(fx, "fetch_rates", fetch)
        for number, day in (("FV/1/2027", "2027-03-31"), ("FV/2/2027", "2027-07-30")):
            _invoice(conn, number, _snapshot(currency="USD", sale_date=day, issue=day))
        conn.commit()

        rows = register.register_for(conn, _config(), "jdg", 2027)

        assert [r.amount_pln for r in rows] == [Decimal("4000.00")] * 2

    def test_a_usd_row_converts_at_the_nbp_table_before_the_revenue_date(self, conn):
        _rates(conn, [
            ("USD", date(2027, 7, 29), "4.1300", "145/A/NBP/2027"),
            ("USD", date(2027, 7, 30), "4.1458", "146/A/NBP/2027"),
        ])
        _invoice(conn, "FV/7/2027", _snapshot(currency="USD", lines=[
            {"net": "5000.00", "ryczalt_rate": "12"},
        ], fx_rate="4.1458"))

        [row] = register.register_for(conn, _config(), "jdg", 2027, fetch=False)

        assert row.revenue_date == date(2027, 7, 31)
        assert row.rate.ref == "146/A/NBP/2027"
        assert row.amount_pln == Decimal("20729.00")
        assert row.by_rate == {"12": Decimal("20729.00")}
        assert row.note == ""

    def test_a_prepaid_row_converts_at_the_table_before_the_payment(self, conn):
        _rates(conn, [
            ("USD", date(2027, 7, 16), "4.0000", "136/A/NBP/2027"),
            ("USD", date(2027, 7, 30), "4.1458", "146/A/NBP/2027"),
        ])
        _invoice(conn, "FV/7/2027", _snapshot(currency="USD", fx_rate="4.1458"),
                 status="paid", paid_date="2027-07-19")

        [row] = register.register_for(conn, _config(), "jdg", 2027, fetch=False)

        assert row.revenue_date == date(2027, 7, 19)
        assert row.rate.rate == Decimal("4.0000")
        assert row.amount_pln == Decimal("4000.00")

    @pytest.mark.parametrize("day", [date(2027, 3, 1), date(2027, 7, 26)])
    @pytest.mark.parametrize("nbp", [True, False])
    def test_a_rate_that_may_not_be_the_last_table_is_no_rate(self, conn, day, nbp):
        """Without fetching, the store answers whatever it has, however old."""
        _rates(conn, [("USD", day, "3.9000", "040/A/NBP/2027")])
        _invoice(conn, "FV/7/2027", _snapshot(currency="USD", fx_rate="4.1458"))

        [row] = register.register_for(conn, _config(), "jdg", 2027, fetch=False, nbp=nbp)

        assert row.amount_pln is None
        assert "no NBP rate for USD" in row.note
        assert ("fx_sources" in row.note) is not nbp

    def test_the_rate_the_invoice_froze_for_that_day_is_used_after_a_holiday(self, conn):
        _rates(conn, [("USD", date(2027, 7, 29), "4.1300", "145/A/NBP/2027")])
        snapshot = _snapshot(currency="USD", fx_rate="4.1300")
        snapshot["fx"]["rate_date"] = "2027-07-29"
        _invoice(conn, "FV/7/2027", snapshot)

        [row] = register.register_for(conn, _config(), "jdg", 2027, fetch=False)

        assert row.amount_pln == Decimal("4130.00")

    def test_a_pln_row_needs_no_rate(self, conn):
        _invoice(conn, "FV/1/2027", _snapshot(currency="PLN"), client="krak")
        [row] = register.register_for(conn, _config(), "jdg", 2027, fetch=False)
        assert row.rate is None
        assert row.amount_pln == row.amount == Decimal("1000.00")

    def test_two_ryczalt_rates_split_with_the_remainder_on_the_largest_share(self, conn):
        _rates(conn, [("USD", date(2027, 7, 30), "3.3333", "146/A/NBP/2027")])
        _invoice(conn, "FV/7/2027", _snapshot(currency="USD", fx_rate="3.3333", lines=[
            {"net": "200.00", "ryczalt_rate": "12"},
            {"net": "100.00", "ryczalt_rate": "8.5"},
        ]))

        [row] = register.register_for(conn, _config(), "jdg", 2027, fetch=False)

        # 300 USD x 3.3333 = 999.99; two thirds is 666.66, one third 333.33,
        # and the cent left over goes on the larger share.
        assert row.amount_pln == Decimal("999.99")
        assert row.by_rate == {"12": Decimal("666.66"), "8.5": Decimal("333.33")}
        assert sum(row.by_rate.values()) == row.amount_pln

        uneven = register.split_by_rate(
            _snapshot(lines=[{"net": "1.00", "ryczalt_rate": "12"},
                             {"net": "1.00", "ryczalt_rate": "8.5"},
                             {"net": "1.00", "ryczalt_rate": "3"}]),
            Decimal("100.00"),
        )
        assert sum(uneven.values()) == Decimal("100.00")
        assert sorted(uneven.values()) == [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")]

    def test_a_vat_payers_revenue_is_the_net_without_the_vat(self, conn):
        """Art. 14 ust. 1 PIT, through art. 6 ust. 1a of the ryczałt act: a VAT payer's
        revenue is the amount due less the VAT due."""
        _rates(conn, [("EUR", date(2027, 7, 30), "4.0000", "146/A/NBP/2027")])
        snap = _snapshot(currency="EUR", fx_rate="4.0000", rate_code="23", lines=[
            {"net": "1000.00", "ryczalt_rate": "12"},
            {"net": "500.00", "ryczalt_rate": "8.5"},
        ], buyer="Krakowska Pracownia sp. z o.o.")
        snap["lines"][1]["rate_code"] = "8"
        snap["totals"] = [
            {"rate_code": "23", "net": "1000.00", "vat": "230.00", "vat_pln": "920.00"},
            {"rate_code": "8", "net": "500.00", "vat": "40.00", "vat_pln": "160.00"},
        ]
        snap.update(vat_total="270.00", gross_total="1770.00")
        _invoice(conn, "FV/7/2027", snap, client="krak")

        [row] = register.register_for(conn, _config(), "jdg", 2027, fetch=False)

        assert row.amount == Decimal("1500.00")
        assert row.amount_pln == Decimal("6000.00")
        assert row.by_rate == {"12": Decimal("4000.00"), "8.5": Decimal("2000.00")}

    def test_a_line_without_a_ryczalt_rate_is_flagged(self, conn):
        _invoice(conn, "FV/1/2027", _snapshot(lines=[
            {"net": "600.00", "ryczalt_rate": "12"},
            {"net": "400.00", "ryczalt_rate": ""},
        ]), client="krak")

        [row] = register.register_for(conn, _config(), "jdg", 2027, fetch=False)

        assert row.note == register.MISSING_RYCZALT_NOTE
        assert row.by_rate == {"12": Decimal("600.00"), "?": Decimal("400.00")}
        assert row.flagged
        totals = register.register_totals([row])
        assert totals["by_rate"] == {"12": "600.00", "?": "400.00"}
        assert totals["total"] == "1000.00"

    def test_voided_and_other_years_and_other_entities_are_left_out(self, conn):
        _invoice(conn, "FV/1/2027", _snapshot(sale_date="2027-03-03", issue="2027-03-03"))
        _invoice(conn, "FV/2/2027", _snapshot(sale_date="2027-03-04", issue="2027-03-04"),
                 status="voided")
        _invoice(conn, "FV/9/2026", _snapshot(sale_date="2026-12-30", issue="2027-01-02"))
        _invoice(conn, "INV-000001", _snapshot(sale_date="2027-03-05", issue="2027-03-05"),
                 entity="llc")

        rows = register.register_for(conn, _config(), "jdg", 2027, fetch=False)

        assert [r.document for r in rows] == ["FV/1/2027"]
        assert [r.lp for r in rows] == [1]
        assert [r.document for r in register.register_for(conn, _config(), "jdg", 2026,
                                                          fetch=False)] == ["FV/9/2026"]

    def test_a_row_with_no_nbp_rate_has_no_pln_amount_and_says_why(self, conn):
        _invoice(conn, "FV/7/2027", _snapshot(currency="USD", fx_rate="4.1458"))
        [row] = register.register_for(conn, _config(), "jdg", 2027, fetch=False)
        assert row.amount_pln is None
        assert row.flagged
        assert "no NBP rate for USD" in row.note
        assert register.register_totals([row])["unconverted"] == 1

    def test_rows_are_numbered_by_revenue_date(self, conn):
        _invoice(conn, "FV/2/2027", _snapshot(sale_date="2027-05-10", issue="2027-05-10"))
        _invoice(conn, "FV/1/2027", _snapshot(sale_date="2027-04-10", issue="2027-04-10"))
        rows = register.register_for(conn, _config(), "jdg", 2027, fetch=False)
        assert [(r.lp, r.document) for r in rows] == [(1, "FV/1/2027"), (2, "FV/2/2027")]

    def test_every_year_is_listed_and_numbered_on_its_own(self, conn):
        _invoice(conn, "FV/1/2027", _snapshot(sale_date="2027-04-10", issue="2027-04-10"))
        _invoice(conn, "FV/1/2026", _snapshot(sale_date="2026-04-10", issue="2026-04-10"))
        _invoice(conn, "FV/2/2026", _snapshot(sale_date="2026-05-10", issue="2026-05-10"))

        view = register.register_view(conn, _config(), "jdg", None, limit_year=2027, fetch=False)

        assert [(r["lp"], r["document"]) for r in view["rows"]] == [
            (1, "FV/1/2026"), (2, "FV/2/2026"), (1, "FV/1/2027"),
        ]
        assert view["year"] is None
        assert view["exempt_limit"]["year"] == 2027


class TestCsv:
    def test_the_header_is_jpk_ewp_order(self, conn):
        _rates(conn, [("USD", date(2027, 7, 30), "4.1458", "146/A/NBP/2027")])
        _invoice(conn, "FV/7/2027", _snapshot(currency="USD", fx_rate="4.1458"))
        text = register.register_csv(register.register_for(conn, _config(), "jdg", 2027,
                                                           fetch=False))
        rows = list(csv.reader(io.StringIO(text)))
        assert rows[0] == [
            "Lp", "data wpisu", "data uzyskania przychodu", "nr dowodu", "kontrahent", "waluta",
            "kwota w walucie", "kurs", "tabela NBP",
            "17%", "15%", "14%", "12.5%", "12%", "10%", "8.5%", "5.5%", "3%",
            "razem", "uwagi",
        ]
        assert rows[1] == [
            "1", "2027-07-31", "2027-07-31", "FV/7/2027", "Alpine Research Foundation", "USD",
            "1000.00", "4.1458", "146/A/NBP/2027", "", "", "", "", "4145.80", "", "", "", "",
            "4145.80", "",
        ]


def _zw(net, *, sale_date="2027-05-10"):
    return _snapshot(currency="PLN", sale_date=sale_date, issue=sale_date, rate_code="zw",
                     lines=[{"net": net, "ryczalt_rate": "12"}], buyer="Krakowska Pracownia")


class TestExemptLimit:
    def test_79_percent_is_ok_and_80_percent_warns(self, conn):
        entity = _entity()
        _invoice(conn, "FV/1/2027", _zw("189600.00"), client="krak")
        status = vat.exempt_limit_status(conn, entity, 2027)
        assert status.limit == Decimal("240000")
        assert status.used == Decimal("189600.00")
        assert status.level == "ok"
        assert status.as_dict()["percent"] == "79.0"

        _invoice(conn, "FV/2/2027", _zw("2400.00"), client="krak")
        status = vat.exempt_limit_status(conn, entity, 2027)
        assert status.as_dict()["percent"] == "80.0"
        assert status.level == "warning"

    def test_only_zw_lines_of_live_invoices_in_the_year_count(self, conn):
        _invoice(conn, "FV/1/2027", _zw("1000.00"), client="krak")
        _invoice(conn, "FV/2/2027", _zw("5000.00"), status="voided", client="krak")
        _invoice(conn, "FV/3/2027", _zw("7000.00", sale_date="2026-12-31"), client="krak")
        _invoice(conn, "FV/4/2027", _snapshot(currency="USD", fx_rate="4.0", sale_date="2027-05-01",
                                              issue="2027-05-01"))
        assert vat.exempt_limit_status(conn, _entity(), 2027).used == Decimal("1000.00")

    def test_a_zw_sale_in_a_foreign_currency_counts_at_its_frozen_rate(self, conn):
        snap = _snapshot(currency="EUR", fx_rate="4.2500", sale_date="2027-05-10",
                         issue="2027-05-10", rate_code="zw")
        _invoice(conn, "FV/1/2027", snap, client="krak")
        assert vat.exempt_limit_status(conn, _entity(), 2027).used == Decimal("4250.00")

    def test_the_first_year_is_pro_rata_by_days(self, conn):
        status = vat.exempt_limit_status(conn, _entity(business_start="2027-07-01"), 2027)
        # 184 of 365 days.
        assert status.prorated
        assert status.limit == Decimal("120986.30")
        assert status.full_limit == Decimal("240000")
        later = vat.exempt_limit_status(conn, _entity(business_start="2027-07-01"), 2028)
        assert not later.prorated

    def test_a_year_missing_from_the_data_file_takes_the_latest_before_it(self, conn):
        status = vat.exempt_limit_status(conn, _entity(), 2031)
        assert status.fallback
        assert status.limit_year == max(vat.vat_limits())

    def test_a_registered_or_foreign_entity_has_no_status(self, conn):
        assert vat.exempt_limit_status(conn, _entity(vat_status="registered"), 2027) is None
        assert vat.exempt_limit_status(conn, _entity(jurisdiction=""), 2027) is None

    def test_an_invoice_that_would_cross_the_limit_is_refused(self, conn):
        _invoice(conn, "FV/1/2027", _zw("239500.00"), client="krak")
        config = _config()
        entries = [WorkEntry(date=date(2027, 5, 10), client="krak", service="consulting", qty=5,
                             uid="u1")]
        sale = {"date": "2027-05-10", "period": None}

        exact = vat.build_tax_snapshot(
            config, config.companies["jdg"], config.clients["krak"], entries,
            date(2027, 5, 10), sale, currency="PLN", conn=conn,
        )
        assert exact["totals"][0]["rate_code"] == "zw"

        with pytest.raises(vat.InvoiceTaxError) as caught:
            vat.build_tax_snapshot(
                config, config.companies["jdg"], config.clients["krak"], entries,
                date(2027, 5, 10), sale, currency="PLN", conn=conn,
                exempt_pending={2027: Decimal("1.00")},
            )
        assert caught.value.code == "exempt_limit_exceeded"
        assert "switch the entity's VAT status to registered" in caught.value.message

    def test_a_crossing_within_the_first_year_uses_the_pro_rata_limit(self, conn):
        entity = _entity(business_start="2027-07-01")
        config = _config(entity)
        _invoice(conn, "FV/1/2027", _zw("120000.00", sale_date="2027-08-10"), client="krak")
        entries = [WorkEntry(date=date(2027, 8, 11), client="krak", service="consulting",
                             qty=10, uid="u2")]
        with pytest.raises(vat.InvoiceTaxError) as caught:
            vat.build_tax_snapshot(
                config, entity, config.clients["krak"], entries, date(2027, 8, 11),
                {"date": "2027-08-11", "period": None}, currency="PLN", conn=conn,
            )
        assert caught.value.code == "exempt_limit_exceeded"


_TOML = (
    'invoice_output = "invoices"\nnext_invoice_number = 1\ndefault_entity = "jdg"\n\n'
    '[companies.jdg]\nname = "Jan Testowy Consulting"\ncurrency = "PLN"\n'
    f'jurisdiction = "PL"\ntax_id = "{_SELLER_NIP}"\nvat_status = "exempt_subjective"\n'
    'number_pattern = "FV/{seq}/{yyyy}"\n\n'
    '[clients.krak]\nname = "Krakowska Pracownia sp. z o.o."\nterms = 14\ncountry = "PL"\n'
    f'tax_id = "{_BUYER_NIP}"\n\n'
    '[services.consulting]\ndisplay_name = "Consulting"\nrate = 1000\ntype = "hours"\n'
    'ryczalt_rate = "12"\n'
)


class TestGeneration:
    """The limit through the real issue path: preview running total, refusal, the bell input."""

    def _setup(self, tmp_path, monkeypatch, used: str):
        from istota.money import db
        from istota.money.core import invoicing as invoicing_mod
        from istota.money.core.invoicing import parse_invoicing_config
        from istota.money.work import add_work_entry, ensure_store

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(f'accounting_path = "{tmp_path}"\n' + _TOML)

        def fake_pdf(html, output_path, **kwargs):
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"%PDF-1.4")

        monkeypatch.setattr(invoicing_mod, "generate_invoice_pdf", fake_pdf)
        monkeypatch.setattr(fx, "fetch_rates", lambda *a, **k: [])
        today = date.today()
        with db.get_db(ensure_store(tmp_path)) as c:
            _invoice(c, "FV/0/X", _zw(used, sale_date=today.isoformat()), client="krak")
        add_work_entry(tmp_path, today.isoformat(), "krak", "consulting", qty=10)
        return config_file, parse_invoicing_config(config_file)

    def test_the_preview_carries_the_running_total(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period

        config_file, config = self._setup(tmp_path, monkeypatch, "182000.00")
        [summary] = generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, dry_run=True,
        )
        limit = summary["exempt_limit"]
        assert limit["used"] == "182000.00"
        assert limit["pending"] == "10000.00"
        assert limit["percent"] == "80.0"
        assert limit["level"] == "warning"

    def test_issuing_past_the_limit_is_refused_and_nothing_is_written(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import InvoicesRefused, generate_invoices_for_period
        from istota.money.work import list_invoices

        config_file, config = self._setup(tmp_path, monkeypatch, "235000.00")
        with pytest.raises(InvoicesRefused) as caught:
            generate_invoices_for_period(
                config=config, config_path=config_file, accounting_path=tmp_path,
                data_dir=tmp_path,
            )
        assert caught.value.code == "exempt_limit_exceeded"
        assert [r.number for r in list_invoices(tmp_path)] == ["FV/0/X"]

    def test_an_issued_invoice_reports_the_status_after_it(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period

        config_file, config = self._setup(tmp_path, monkeypatch, "190000.00")
        [summary] = generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path,
        )
        assert summary["exempt_limit"]["used"] == "200000.00"
        assert summary["exempt_limit"]["pending"] == "0.00"
        assert summary["exempt_limit"]["level"] == "warning"


class TestBell:
    def _status(self, used="200000.00", level="warning"):
        return {"entity": "jdg", "year": 2027, "limit": "240000", "used": used,
                "percent": "83.3", "level": level, "prorated": False}

    def test_a_warning_writes_one_row_and_an_unchanged_status_writes_none(self, tmp_path):
        from istota import db as framework_db
        from istota.config import Config
        from istota.notifications import sources
        from istota.notifications.resolvers import money_vat_limit

        config = Config(db_path=tmp_path / "istota.db")
        framework_db.init_db(config.db_path)
        statuses = [self._status()]
        assert money_vat_limit.publish(None, config.db_path, "alice", statuses, web=True) == 1
        assert money_vat_limit.publish(None, config.db_path, "alice", statuses, web=True) == 0
        assert money_vat_limit.publish(
            None, config.db_path, "alice", [self._status(used="210000.00")], web=True,
        ) == 1
        assert money_vat_limit.publish(
            None, config.db_path, "alice", [self._status(level="ok")], web=True,
        ) == 0
        with framework_db.get_db(config.db_path) as conn:
            rows = conn.execute(
                "SELECT dedup_key, title, occurrences FROM notifications "
                "WHERE source = 'money_vat_limit'"
            ).fetchall()
            handed = conn.execute(
                "SELECT count(*) FROM shared_kv WHERE namespace = '_notification_delivery'"
            ).fetchone()[0]
        assert [(r["dedup_key"], r["occurrences"]) for r in rows] == [("exempt:jdg:2027", 2)]
        assert "83.3%" in rows[0]["title"]
        assert handed >= 1
        assert sources.get_resolver("money_vat_limit") is not None


def test_the_limits_file_names_its_source_for_every_year():
    limits = vat.vat_limits()
    assert limits[2026]["limit"] == Decimal("240000")
    for entry in limits.values():
        assert entry["source"]
        date.fromisoformat(entry["checked"])
