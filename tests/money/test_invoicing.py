"""Tests for money.core.invoicing module."""

import json
import sqlite3
import types
from datetime import date
from pathlib import Path

import pytest


def _skip_unless_weasyprint():
    """Skip if weasyprint is not importable (missing module or native libs)."""
    try:
        import weasyprint  # noqa: F401
    except (ImportError, OSError) as exc:
        pytest.skip(f"weasyprint not usable: {exc}")

from istota.money.core.invoicing import (
    build_line_items,
    create_income_posting,
    find_invoice_pdf,
    format_invoice_number,
    generate_invoice,
    generate_invoice_html,
    group_entries_by_bundle,
    parse_invoicing_config,
    resolve_bank_account,
    resolve_currency,
    resolve_entity,
    update_invoice_number,
)
from istota.money.core.models import (
    ClientConfig,
    CompanyConfig,
    Invoice,
    InvoiceLineItem,
    InvoicingConfig,
    ServiceConfig,
    WorkEntry,
)


class TestParseInvoicingConfig:
    def test_single_entity(self, tmp_path):
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            'accounting_path = "accounting"\n'
            'next_invoice_number = 42\n\n'
            '[company]\nname = "My Company"\naddress = "123 Main"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[services.consulting]\ndisplay_name = "Consulting"\nrate = 150\n'
        )
        config = parse_invoicing_config(config_file)
        assert config.next_invoice_number == 42
        assert config.company.name == "My Company"
        assert "acme" in config.clients
        assert config.clients["acme"].name == "Acme Corp"
        assert "consulting" in config.services
        assert config.services["consulting"].rate == 150

    def test_multi_entity(self, tmp_path):
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            'accounting_path = "."\nnext_invoice_number = 1\n'
            'default_entity = "personal"\n\n'
            '[companies.personal]\nname = "Personal"\n\n'
            '[companies.llc]\nname = "My LLC"\nbank_account = "Assets:LLC:Bank"\n\n'
            '[clients.acme]\nname = "Acme"\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 200\n'
        )
        config = parse_invoicing_config(config_file)
        assert len(config.companies) == 2
        assert config.default_entity == "personal"
        assert config.companies["llc"].bank_account == "Assets:LLC:Bank"


class TestClientLedgerPosting:
    def test_default_true(self, tmp_path):
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            'accounting_path = "."\nnext_invoice_number = 1\n\n'
            '[company]\nname = "Co"\n\n'
            '[clients.acme]\nname = "Acme"\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 100\n'
        )
        config = parse_invoicing_config(config_file)
        assert config.clients["acme"].ledger_posting is True

    def test_explicit_false(self, tmp_path):
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            'accounting_path = "."\nnext_invoice_number = 1\n\n'
            '[company]\nname = "Co"\n\n'
            '[clients.acme]\nname = "Acme"\n\n'
            '[clients.acme.invoicing]\nledger_posting = false\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 100\n'
        )
        config = parse_invoicing_config(config_file)
        assert config.clients["acme"].ledger_posting is False


class TestBuildLineItems:
    def test_hours(self):
        entries = [WorkEntry(date=date(2026, 1, 1), client="a", service="dev", qty=8)]
        services = {"dev": ServiceConfig(key="dev", display_name="Development", rate=150)}
        items = build_line_items(entries, services)
        assert len(items) == 1
        assert items[0].quantity == 8
        assert items[0].rate == 150
        assert items[0].amount == 1200

    def test_flat_rate(self):
        entries = [WorkEntry(date=date(2026, 1, 1), client="a", service="hosting")]
        services = {"hosting": ServiceConfig(key="hosting", display_name="Hosting", rate=50, type="flat")}
        items = build_line_items(entries, services)
        assert items[0].quantity == 1
        assert items[0].amount == 50

    def test_discount(self):
        entries = [WorkEntry(date=date(2026, 1, 1), client="a", service="dev", qty=10, discount=100)]
        services = {"dev": ServiceConfig(key="dev", display_name="Dev", rate=100)}
        items = build_line_items(entries, services)
        assert items[0].amount == 900

    def test_unknown_service_skipped(self):
        entries = [WorkEntry(date=date(2026, 1, 1), client="a", service="unknown")]
        services = {"dev": ServiceConfig(key="dev", display_name="Dev", rate=100)}
        items = build_line_items(entries, services)
        assert len(items) == 0

    def test_hours_amount_fallback_when_no_qty(self):
        """Hours-type entry with amount but no qty uses amount as fallback."""
        entries = [WorkEntry(date=date(2026, 1, 1), client="a", service="dev", amount=1200)]
        services = {"dev": ServiceConfig(key="dev", display_name="Development", rate=150)}
        items = build_line_items(entries, services)
        assert len(items) == 1
        assert items[0].amount == 1200
        assert items[0].quantity == 1
        assert items[0].rate == 1200

    def test_hours_qty_takes_precedence_over_amount(self):
        """When both qty and amount are set, qty*rate is used for hours type."""
        entries = [WorkEntry(date=date(2026, 1, 1), client="a", service="dev", qty=8, amount=999)]
        services = {"dev": ServiceConfig(key="dev", display_name="Development", rate=150)}
        items = build_line_items(entries, services)
        assert len(items) == 1
        assert items[0].amount == 1200  # 8 * 150, not 999

    def test_days_amount_fallback_when_no_qty(self):
        """Days-type entry with amount but no qty uses amount as fallback."""
        entries = [WorkEntry(date=date(2026, 1, 1), client="a", service="retainer", amount=3000)]
        services = {"retainer": ServiceConfig(key="retainer", display_name="Monthly Retainer", rate=500, type="days")}
        items = build_line_items(entries, services)
        assert len(items) == 1
        assert items[0].amount == 3000
        assert items[0].quantity == 1


class TestGroupEntriesByBundle:
    def test_unbundled(self):
        entries = [
            WorkEntry(date=date(2026, 1, 1), client="a", service="dev"),
            WorkEntry(date=date(2026, 1, 2), client="a", service="consulting"),
        ]
        client = ClientConfig(key="a", name="A")
        groups = group_entries_by_bundle(entries, client)
        assert len(groups) == 1
        assert groups[0][0] == "Services"

    def test_with_separate(self):
        entries = [
            WorkEntry(date=date(2026, 1, 1), client="a", service="dev"),
            WorkEntry(date=date(2026, 1, 2), client="a", service="expenses"),
        ]
        client = ClientConfig(key="a", name="A", separate=["expenses"])
        groups = group_entries_by_bundle(entries, client)
        assert len(groups) == 2

    def test_a_flagged_entry_gets_a_group_of_its_own(self):
        flagged = WorkEntry(date=date(2026, 1, 1), client="a", service="dev", uid="u1", separate=True)
        other = WorkEntry(date=date(2026, 1, 2), client="a", service="dev", uid="u2")
        groups = group_entries_by_bundle([flagged, other], ClientConfig(key="a", name="A"))
        assert [(name, [e.uid for e in members]) for name, members in groups] == [
            ("dev", ["u1"]), ("Services", ["u2"]),
        ]

    def test_two_flagged_same_service_entries_stay_apart(self):
        entries = [
            WorkEntry(date=date(2026, 1, 1), client="a", service="dev", uid="u1", separate=True),
            WorkEntry(date=date(2026, 1, 2), client="a", service="dev", uid="u2", separate=True),
        ]
        groups = group_entries_by_bundle(entries, ClientConfig(key="a", name="A"))
        assert [[e.uid for e in members] for _, members in groups] == [["u1"], ["u2"]]

    def test_the_flag_wins_over_a_bundle(self):
        entries = [
            WorkEntry(date=date(2026, 1, 1), client="a", service="dev", uid="u1", separate=True),
            WorkEntry(date=date(2026, 1, 2), client="a", service="dev", uid="u2"),
        ]
        client = ClientConfig(
            key="a", name="A", bundles=[{"name": "Build", "services": ["dev"]}],
        )
        groups = group_entries_by_bundle(entries, client)
        assert [(name, [e.uid for e in members]) for name, members in groups] == [
            ("dev", ["u1"]), ("Build", ["u2"]),
        ]


class TestFindInvoicePdf:
    def _make_pdf(self, output_dir: Path, year: str, filename: str) -> Path:
        year_dir = output_dir / year
        year_dir.mkdir(parents=True, exist_ok=True)
        pdf = year_dir / filename
        pdf.write_bytes(b"%PDF-1.4 fake")
        return pdf

    def test_finds_pdf_by_zero_padded_number(self, tmp_path):
        out = tmp_path / "generated"
        expected = self._make_pdf(out, "2026", "Invoice-000007-04_15_2026.pdf")
        found = find_invoice_pdf(out, "INV-000007")
        assert found == expected

    def test_finds_pdf_with_short_number(self, tmp_path):
        out = tmp_path / "generated"
        expected = self._make_pdf(out, "2026", "Invoice-000007-04_15_2026.pdf")
        # The stored invoice number may not be zero-padded the same way.
        found = find_invoice_pdf(out, "INV-7")
        assert found == expected

    def test_returns_none_when_missing(self, tmp_path):
        out = tmp_path / "generated"
        out.mkdir()
        assert find_invoice_pdf(out, "INV-000099") is None

    def test_returns_none_when_dir_absent(self, tmp_path):
        assert find_invoice_pdf(tmp_path / "nope", "INV-000007") is None

    def test_returns_none_for_unparseable_number(self, tmp_path):
        out = tmp_path / "generated"
        self._make_pdf(out, "2026", "Invoice-000007-04_15_2026.pdf")
        assert find_invoice_pdf(out, "garbage") is None


class TestFormatInvoiceNumber:
    def test_format(self):
        assert format_invoice_number(1) == "INV-000001"
        assert format_invoice_number(42) == "INV-000042"
        assert format_invoice_number(123456) == "INV-123456"


class TestGenerateInvoice:
    def test_basic(self):
        entries = [WorkEntry(date=date(2026, 2, 1), client="acme", service="dev", qty=8)]
        client = ClientConfig(key="acme", name="Acme Corp", terms=30)
        company = CompanyConfig(name="My Co")
        services = {"dev": ServiceConfig(key="dev", display_name="Development", rate=150)}

        invoice = generate_invoice(entries, "Services", client, company, services, 1,
                                   date(2026, 3, 1), currency="USD")
        assert invoice.number == "INV-000001"
        assert invoice.total == 1200
        assert invoice.due_date == date(2026, 3, 31)


class TestGenerateInvoiceHtml:
    def test_basic_html(self):
        client = ClientConfig(key="acme", name="Acme Corp", terms=30)
        company = CompanyConfig(name="My Co", address="123 Main")
        items = [InvoiceLineItem(display_name="Dev", description="Work", quantity=8, rate=150, discount=0, amount=1200)]
        inv = Invoice(
            number="INV-000001", date=date(2026, 3, 1),
            due_date=date(2026, 3, 31), client=client, company=company,
            items=items, total=1200, currency="USD",
        )
        html = generate_invoice_html(inv)
        assert "INVOICE" in html
        assert "INV-000001" in html
        assert "Acme Corp" in html
        assert "$1,200.00" in html


class TestInvoiceCurrency:
    """ISSUE-1209: the PDF printed `$` before every amount whatever currency
    the invoice's entity bills in."""

    def _setup(self, tmp_path, monkeypatch, currency_lines):
        from istota.money.core import invoicing as invoicing_mod

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n'
            f'{currency_lines["default"]}\n\n'
            f'[company]\nname = "My Co"\n{currency_lines["entity"]}\n\n'
            f'[clients.acme]\nname = "Acme GmbH"\nterms = 30\n{currency_lines.get("client", "")}\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150\ntype = "hours"\n'
        )
        rendered = []

        def fake_pdf(html, output_path, **kwargs):
            rendered.append(html)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"%PDF-1.4")

        monkeypatch.setattr(invoicing_mod, "generate_invoice_pdf", fake_pdf)
        return config_file, parse_invoicing_config(config_file), rendered

    def test_a_euro_entity_invoice_is_printed_in_euros(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file, config, rendered = self._setup(
            tmp_path, monkeypatch, {"default": "", "entity": 'currency = "EUR"'},
        )
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)

        generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
        )

        (html,) = rendered
        assert "$" not in html
        assert "€1,200.00" in html
        assert "€150.00" in html

    def test_a_manual_invoice_takes_the_default_currency(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import create_manual_invoice

        config_file, config, rendered = self._setup(
            tmp_path, monkeypatch, {"default": 'currency = "GBP"', "entity": ""},
        )
        create_manual_invoice(
            config=config, data_dir=tmp_path, accounting_path=tmp_path,
            invoice_output_dir=tmp_path / "invoices", client_key="acme",
            lines=[{"description": "Retainer", "amount": 1200}],
            config_path=config_file,
        )

        (html,) = rendered
        assert "$" not in html
        assert "£1,200.00" in html

    def test_a_generated_invoice_stores_its_currency(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry, get_invoice

        config_file, config, _rendered = self._setup(
            tmp_path, monkeypatch, {"default": "", "entity": 'currency = "EUR"'},
        )
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)
        generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
        )
        assert get_invoice(tmp_path, "INV-000001").currency == "EUR"

    def test_a_manual_invoice_stores_its_currency(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import create_manual_invoice
        from istota.money.work import get_invoice

        config_file, config, _rendered = self._setup(
            tmp_path, monkeypatch, {"default": 'currency = "GBP"', "entity": ""},
        )
        create_manual_invoice(
            config=config, data_dir=tmp_path, accounting_path=tmp_path,
            invoice_output_dir=tmp_path / "invoices", client_key="acme",
            lines=[{"description": "Retainer", "amount": 1200}],
            config_path=config_file,
        )
        assert get_invoice(tmp_path, "INV-000001").currency == "GBP"

    def test_a_client_currency_wins_over_the_entity(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry, get_invoice

        config_file, config, rendered = self._setup(
            tmp_path, monkeypatch,
            {"default": "", "entity": 'currency = "PLN"', "client": 'currency = "CHF"'},
        )
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)
        generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
        )
        assert get_invoice(tmp_path, "INV-000001").currency == "CHF"
        assert "CHF 1,200.00" in rendered[0]

    def test_a_manual_invoice_takes_the_client_currency(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import create_manual_invoice
        from istota.money.work import get_invoice

        config_file, config, _rendered = self._setup(
            tmp_path, monkeypatch,
            {"default": 'currency = "GBP"', "entity": "", "client": 'currency = "USD"'},
        )
        create_manual_invoice(
            config=config, data_dir=tmp_path, accounting_path=tmp_path,
            invoice_output_dir=tmp_path / "invoices", client_key="acme",
            lines=[{"description": "Retainer", "amount": 1200}],
            config_path=config_file,
        )
        assert get_invoice(tmp_path, "INV-000001").currency == "USD"

    def test_resolve_currency_falls_back_from_the_client(self):
        from istota.money.core.invoicing import resolve_currency

        config = InvoicingConfig(
            accounting_path="", invoice_output="", next_invoice_number=1,
            company=CompanyConfig(name="Co", currency="PLN"), clients={}, services={},
        )
        client = ClientConfig(key="acme", name="Acme")
        assert resolve_currency(config.company, config, client) == "PLN"
        client.currency = "CHF"
        assert resolve_currency(config.company, config, client) == "CHF"
        assert resolve_currency(config.company, config) == "PLN"

    def test_the_stored_currency_wins_over_the_entity(self):
        from istota.money.core.invoicing import invoice_currency

        config = InvoicingConfig(
            accounting_path="", invoice_output="", next_invoice_number=1,
            company=CompanyConfig(name="Co", currency="USD"), clients={}, services={},
        )
        assert invoice_currency("EUR", config.company, config) == "EUR"

    def test_an_invoice_from_before_the_column_takes_the_entity_currency(self):
        from istota.money.core.invoicing import invoice_currency

        config = InvoicingConfig(
            accounting_path="", invoice_output="", next_invoice_number=1,
            company=CompanyConfig(name="Co"), clients={}, services={}, currency="CHF",
        )
        assert invoice_currency("", config.company, config) == "CHF"
        config.company.currency = "EUR"
        assert invoice_currency("", config.company, config) == "EUR"

    def _invoice(self, currency):
        client = ClientConfig(key="acme", name="Acme GmbH", terms=30)
        company = CompanyConfig(name="Alice Consulting")
        items = [InvoiceLineItem(display_name="Dev", description="", quantity=8,
                                 rate=150, discount=25, amount=1175)]
        return Invoice(number="INV-000001", date=date(2026, 3, 1),
                       due_date=date(2026, 3, 31), client=client, company=company,
                       items=items, total=1175, currency=currency)

    def test_every_amount_carries_the_currency(self):
        html = generate_invoice_html(self._invoice("EUR"))
        assert "$" not in html
        for amount in ("€150.00", "€25.00", "€1,175.00"):
            assert amount in html

    def test_a_code_with_no_symbol_prints_the_code(self):
        html = generate_invoice_html(self._invoice("CHF"))
        assert "$" not in html
        assert "CHF 1,175.00" in html

    def test_the_code_is_escaped(self):
        html = generate_invoice_html(self._invoice("<b>X</b>"))
        assert "<b>X</b>" not in html
        assert "&lt;b&gt;X&lt;/b&gt; 1,175.00" in html


class TestIncomePosting:
    def test_create_income_posting(self):
        result = create_income_posting(
            invoice_number="INV-000042",
            client_name="Acme Corp",
            income_lines={"Income:Consulting": 1500, "Income:Dev": 875},
            payment_date=date(2026, 2, 15),
        )
        assert '2026-02-15 * "Acme Corp" "Payment for INV-000042"' in result
        assert "Assets:Bank:Checking  2375.00 USD" in result
        assert "Income:Consulting  -1500.00 USD" in result
        assert "Income:Dev  -875.00 USD" in result

    def test_a_negative_invoice_books_plain_positive_credits(self):
        """A correction's lines are negative; the posting must not print ``--100.00``."""
        result = create_income_posting(
            invoice_number="FV/5/2026", client_name="Gamma",
            income_lines={"Income:Services": -100.0, "Liabilities:VAT:Payable": -23.0},
            payment_date=date(2026, 12, 30), currency="PLN",
        )
        assert "Assets:Bank:Checking  -123.00 PLN" in result
        assert "Income:Services  100.00 PLN" in result
        assert "Liabilities:VAT:Payable  23.00 PLN" in result
        assert "--" not in result

    def test_a_client_name_ending_in_a_backslash_is_quoted(self):
        result = create_income_posting(
            invoice_number="INV-000042",
            client_name='Acme "R&D" Corp\\',
            income_lines={"Income:Dev": 100},
            payment_date=date(2026, 2, 15),
        )
        assert result.startswith(
            '2026-02-15 * "Acme \\"R&D\\" Corp\\\\" "Payment for INV-000042"\n'
        )

    def test_income_lines_by_service_account(self):
        from istota.money.core.invoicing import invoice_income_lines

        entries = [
            WorkEntry(date=date(2026, 1, 1), client="acme", service="dev", qty=8),
            WorkEntry(date=date(2026, 1, 2), client="acme", service="dev", qty=4),
        ]
        services = {"dev": ServiceConfig(key="dev", display_name="Development", rate=150, income_account="Income:Dev")}
        assert invoice_income_lines(entries, services, 1800) == {"Income:Dev": 1800}

    def test_manual_items_go_to_the_default_account(self):
        from istota.money.core.invoicing import invoice_income_lines

        entries = [
            WorkEntry(date=date(2026, 1, 1), client="acme", service="dev", qty=2),
            WorkEntry(date=date(2026, 1, 1), client="acme", service="_manual", amount=300),
        ]
        services = {"dev": ServiceConfig(key="dev", display_name="Dev", rate=150, income_account="Income:Dev")}
        assert invoice_income_lines(entries, services, 600) == {
            "Income:Dev": 300, "Income:Services": 300,
        }

    def test_the_lines_sum_to_the_total_to_the_cent(self):
        from istota.money.core.invoicing import invoice_income_lines

        entries = [
            WorkEntry(date=date(2026, 1, 1), client="acme", service="a", qty=1),
            WorkEntry(date=date(2026, 1, 1), client="acme", service="b", qty=1),
            WorkEntry(date=date(2026, 1, 1), client="acme", service="c", qty=1),
        ]
        services = {
            k: ServiceConfig(key=k, display_name=k, rate=0.335, income_account=f"Income:{k}")
            for k in "abc"
        }
        lines = invoice_income_lines(entries, services, 1.005)
        assert round(sum(lines.values()), 2) == round(1.005, 2)


class TestUpdateInvoiceNumber:
    def test_update(self, tmp_path):
        config = tmp_path / "invoicing.toml"
        config.write_text('next_invoice_number = 42\n')
        update_invoice_number(config, 43)
        assert "next_invoice_number = 43" in config.read_text()


class TestResolveEntity:
    def _config(self):
        personal = CompanyConfig(name="Personal", key="personal")
        llc = CompanyConfig(name="LLC", key="llc", bank_account="Assets:LLC:Bank")
        return InvoicingConfig(
            accounting_path="", invoice_output="", next_invoice_number=1,
            company=personal, clients={}, services={},
            companies={"personal": personal, "llc": llc},
            default_entity="personal",
        )

    def test_default(self):
        config = self._config()
        entity = resolve_entity(config)
        assert entity.name == "Personal"

    def test_client_override(self):
        config = self._config()
        client = ClientConfig(key="acme", name="Acme", entity="llc")
        entity = resolve_entity(config, client_config=client)
        assert entity.name == "LLC"

    def test_entry_override(self):
        config = self._config()
        entry = WorkEntry(date=date(2026, 1, 1), client="acme", service="dev", entity="llc")
        entity = resolve_entity(config, entry=entry)
        assert entity.name == "LLC"

    def test_resolve_bank_account(self):
        config = self._config()
        entity = config.companies["llc"]
        assert resolve_bank_account(entity, config) == "Assets:LLC:Bank"

    def test_resolve_bank_account_default(self):
        config = self._config()
        entity = config.companies["personal"]
        assert resolve_bank_account(entity, config) == "Assets:Bank:Checking"

    def test_resolve_currency(self):
        config = self._config()
        entity = CompanyConfig(name="EUR Co", currency="EUR")
        assert resolve_currency(entity, config) == "EUR"

    def test_resolve_currency_default(self):
        config = self._config()
        entity = config.companies["personal"]
        assert resolve_currency(entity, config) == "USD"


class TestClientCaseInsensitiveMatching:
    """Invoice generation should match work entries to config clients case-insensitively."""

    def test_generate_invoices_matches_uppercase_entries(self, tmp_path):
        """Entries with uppercase client key should match lowercase config key."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme Inc"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        config = parse_invoicing_config(config_file)

        # add_work_entry now normalizes to lowercase, so this tests the full flow
        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert len(results) == 1
        assert results[0]["client"] == "Acme Inc"
        assert results[0]["total"] == 1200.0


class TestMixedCaseEntryClient:
    """ISSUE-1026: an entry stored as `Acme` against `[clients.acme]` was
    accepted by the grouping loop and dropped by the build loop's exact lookup,
    so it was due forever and never invoiced."""

    def _setup(self, tmp_path):
        from istota.money.work import add_work_entry, write_transaction

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme Inc"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        add_work_entry(tmp_path, "2026-11-03", "acme", "dev", qty=2)
        # The legacy TOML import kept the client's case; no other writer does.
        with write_transaction(tmp_path) as conn:
            conn.execute("UPDATE work_entries SET client = 'Acme'")
        return parse_invoicing_config(config_file), config_file

    def test_a_period_run_bills_it_under_the_config_key(self, tmp_path):
        from istota.money.core.invoicing import generate_invoices_for_period

        config, config_file = self._setup(tmp_path)
        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            period="2026-11", dry_run=True,
        )
        assert [(r["client_key"], r["total"]) for r in results] == [("acme", 300.0)]

    def test_a_run_naming_the_entry_bills_it(self, tmp_path):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import load_work_entries

        config, config_file = self._setup(tmp_path)
        (entry,) = load_work_entries(tmp_path)
        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            entry_uids=[entry.uid], dry_run=True,
        )
        assert [r["entry_uids"] for r in results] == [[entry.uid]]


class TestClientKeyResolution:
    """ISSUE-1026: one case-blind answer for every lookup of an entry's client."""

    def _config(self, *keys):
        personal = CompanyConfig(name="Personal", key="personal")
        llc = CompanyConfig(name="LLC", key="llc", bank_account="Assets:LLC:Bank")
        return InvoicingConfig(
            accounting_path="", invoice_output="", next_invoice_number=1,
            company=personal,
            clients={k: ClientConfig(key=k, name=f"{k} Inc", entity="llc") for k in keys},
            services={"dev": ServiceConfig(key="dev", display_name="Dev", rate=100)},
            companies={"personal": personal, "llc": llc},
            default_entity="personal",
        )

    def test_either_side_may_carry_the_capital(self):
        from istota.money.core.invoicing import client_config_key

        assert client_config_key(self._config("acme"), "Acme") == "acme"
        # A legacy config imported `[clients.Acme]` as written.
        assert client_config_key(self._config("Acme"), "acme") == "Acme"

    def test_two_keys_differing_only_in_case_are_not_guessed(self):
        from istota.money.core.invoicing import client_config_key

        config = self._config("Acme", "acme")
        assert client_config_key(config, "acme") == "acme"
        assert client_config_key(config, "ACME") is None

    def test_payment_matching_resolves_the_clients_entity(self):
        from istota.money.invoice_review import open_invoice

        entry = WorkEntry(date=date(2026, 11, 3), client="Acme", service="dev", qty=1,
                          invoice="INV-000001", invoice_date=date(2026, 11, 30))
        # A row stored with no entity resolves through the entry's client.
        invoice = open_invoice(self._config("acme"), "INV-000001", [entry], total=100.0,
                               entity="", currency="")
        assert invoice.bank_account == "Assets:LLC:Bank"
        # A stored entity wins over the client's (ISSUE-1056).
        invoice = open_invoice(self._config("acme"), "INV-000001", [entry], total=100.0,
                               entity="personal", currency="")
        assert invoice.bank_account != "Assets:LLC:Bank"

    def test_payment_matching_takes_the_currency_the_invoice_was_issued_in(self):
        from istota.money.invoice_review import open_invoice

        config = self._config("acme")
        config.companies["llc"].currency = "EUR"
        entry = WorkEntry(date=date(2026, 11, 3), client="acme", service="dev", qty=1,
                          invoice="INV-000001", invoice_date=date(2026, 11, 30))
        stored = open_invoice(config, "INV-000001", [entry], total=100.0, entity="llc",
                              currency="CHF")
        legacy = open_invoice(config, "INV-000001", [entry], total=100.0, entity="llc",
                              currency="")
        assert (stored.currency, legacy.currency) == ("CHF", "EUR")

    def test_the_work_list_does_not_call_the_client_unknown(self):
        from istota.money.routes import _work_row

        entry = WorkEntry(date=date(2026, 11, 3), client="Acme", service="dev", qty=1,
                          uid="a1")
        row = _work_row(entry, self._config("acme"))
        assert "unknown_client" not in row["warnings"]
        assert row["client_name"] == "acme Inc"

    def test_the_invoice_list_names_the_client(self):
        from istota.money.core.invoicing import invoice_summary
        from istota.money.core.models import InvoiceRecord

        record = InvoiceRecord(number="INV-000001", client="Acme", entity="llc",
                               issue_date=date(2026, 11, 30), total=100.0, status="open")
        assert invoice_summary(record, self._config("acme"))["client"] == "acme Inc"


class TestDryRunDoesNotMutate:
    """Dry-run must not stamp entries, create PDFs, or update config."""

    def _make_config(self, tmp_path):
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        return config_file

    def test_dry_run_does_not_stamp_entries(self, tmp_path):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry, get_uninvoiced_entries

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)
        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert len(results) == 1

        # Entries must still be uninvoiced
        uninvoiced = get_uninvoiced_entries(tmp_path)
        assert len(uninvoiced) == 1
        assert uninvoiced[0].invoice == ""

    def test_dry_run_does_not_update_invoice_number(self, tmp_path):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)
        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8)

        generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )

        # Config file must still have original invoice number
        reloaded = parse_invoicing_config(config_file)
        assert reloaded.next_invoice_number == 1

    def test_dry_run_does_not_create_pdfs(self, tmp_path):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)
        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert "file" not in results[0]
        invoice_dir = tmp_path / "invoices"
        assert not invoice_dir.exists() or not list(invoice_dir.rglob("*.pdf"))

    def test_real_run_after_dry_run_still_finds_entries(self, tmp_path):
        """Running generate after dry-run must still find the entries."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)
        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8)

        # Dry run first
        dry_results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert len(dry_results) == 1

        # Real run must still find entries
        # Re-parse config since it may have been updated (it shouldn't be)
        config = parse_invoicing_config(config_file)

        _skip_unless_weasyprint()

        real_results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=False,
        )
        assert len(real_results) == 1
        assert "file" in real_results[0]


class TestSkipUnmatchedService:
    """Entries with services not in config must not be stamped or invoiced."""

    def _make_config(self, tmp_path):
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        return config_file

    def test_unknown_service_not_stamped(self, tmp_path):
        """Entry with unknown service must not get an invoice number."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry, load_work_entries

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)

        # "consulting" is not a configured service — only "dev" exists
        add_work_entry(tmp_path, "2026-03-01", "acme", "consulting", qty=8)

        _skip_unless_weasyprint()

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
        )
        # No billable items → no invoices
        assert results == []

        # Entry must remain uninvoiced
        entries = load_work_entries(tmp_path)
        assert len(entries) == 1
        assert entries[0].invoice == ""

    def test_unknown_service_dry_run_returns_empty(self, tmp_path):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)
        add_work_entry(tmp_path, "2026-03-01", "acme", "consulting", qty=8)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert results == []

    def test_mixed_known_and_unknown_services(self, tmp_path):
        """Only entries with known services get invoiced."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry, load_work_entries

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)

        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8)
        add_work_entry(tmp_path, "2026-03-02", "acme", "consulting", qty=4)

        _skip_unless_weasyprint()

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
        )
        assert len(results) == 1
        assert results[0]["items"] == 1
        assert results[0]["total"] == 1200.0

        entries = load_work_entries(tmp_path)
        # "dev" entry stamped, "consulting" entry NOT stamped
        dev_entry = [e for e in entries if e.service == "dev"][0]
        consulting_entry = [e for e in entries if e.service == "consulting"][0]
        assert dev_entry.invoice == "INV-000001"
        assert consulting_entry.invoice == ""

    def test_invoice_number_not_bumped_for_empty(self, tmp_path):
        """Invoice number counter must not advance for skipped groups."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)
        add_work_entry(tmp_path, "2026-03-01", "acme", "consulting", qty=8)

        _skip_unless_weasyprint()

        generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
        )
        reloaded = parse_invoicing_config(config_file)
        assert reloaded.next_invoice_number == 1  # unchanged


class TestDryRunWithAmounts:
    """Dry-run should correctly report items and totals for entries with amounts."""

    def _make_config(self, tmp_path):
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150\ntype = "hours"\n'
            'income_account = "Income:Dev"\n\n'
            '[services.expenses]\ndisplay_name = "Expenses"\nrate = 0\ntype = "other"\n'
            'income_account = "Income:Reimbursement"\n'
        )
        return config_file

    def test_dry_run_hours_with_qty(self, tmp_path):
        """Standard hours entry with qty shows correct items and total."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)

        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert len(results) == 1
        assert results[0]["items"] == 1
        assert results[0]["total"] == 1200.0

    def test_dry_run_other_type_with_amount(self, tmp_path):
        """'other' type entry with amount shows correct items and total."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)

        add_work_entry(tmp_path, "2026-03-01", "acme", "expenses", amount=500)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert len(results) == 1
        assert results[0]["items"] == 1
        assert results[0]["total"] == 500.0

    def test_dry_run_hours_with_amount_no_qty(self, tmp_path):
        """Hours-type entry with amount but no qty should use amount as fallback."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)

        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", amount=1200)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert len(results) == 1
        assert results[0]["items"] == 1
        assert results[0]["total"] == 1200.0

    def test_dry_run_mixed_entries(self, tmp_path):
        """Mix of hours (with qty) and amount-only entries."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = self._make_config(tmp_path)
        config = parse_invoicing_config(config_file)

        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8)
        add_work_entry(tmp_path, "2026-03-15", "acme", "dev", amount=500)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert len(results) == 1
        assert results[0]["items"] == 2
        assert results[0]["total"] == 1700.0  # 8*150 + 500


class TestResolve:
    def test_relative_path(self, tmp_path):
        from istota.money.cli import _resolve
        result = _resolve(tmp_path, "config/invoicing.toml")
        assert result == tmp_path / "config/invoicing.toml"

    def test_absolute_path_unchanged(self, tmp_path):
        from istota.money.cli import _resolve
        result = _resolve(tmp_path, "/etc/moneyman/config.toml")
        assert result == Path("/etc/moneyman/config.toml")


class TestLoadInvoicingConfigReturnsResolvedPaths:
    """_load_invoicing_config must return absolute paths so PDFs land in data_dir."""

    def _make_config(self, tmp_path, accounting_path=".", invoice_output="invoices/generated"):
        from istota.money import config_store
        from istota.money.cli import Context
        from istota.money.core.models import CompanyConfig, InvoicingConfig
        db_path = tmp_path / "money.db"
        config_store.init_db(db_path)
        config_store.save_invoicing(db_path, InvoicingConfig(
            accounting_path=accounting_path, invoice_output=invoice_output,
            next_invoice_number=1,
            company=CompanyConfig(name="Co", key="co"),
            clients={}, services={},
            companies={"co": CompanyConfig(name="Co", key="co")},
            default_entity="co",
        ))
        ctx = Context()
        ctx.data_dir = tmp_path / "data"
        ctx.data_dir.mkdir()
        ctx.db_path = db_path
        return ctx

    def test_invoice_output_dir_resolved_relative_to_data_dir(self, tmp_path):
        """invoice_output should resolve relative to data_dir, not accounting_path."""
        from istota.money.cli import _load_invoicing_config
        ctx = self._make_config(tmp_path, accounting_path="accounting", invoice_output="invoices/generated")
        _, accounting_path, invoice_output_dir = _load_invoicing_config(ctx)
        # accounting_path is data_dir / "accounting"
        assert accounting_path == ctx.data_dir / "accounting"
        # invoice_output_dir is data_dir / "invoices/generated" (NOT accounting/invoices/generated)
        assert invoice_output_dir == ctx.data_dir / "invoices/generated"

    def test_invoice_output_dir_is_absolute(self, tmp_path):
        """Returned invoice_output_dir must be absolute."""
        from istota.money.cli import _load_invoicing_config
        ctx = self._make_config(tmp_path)
        _, _, invoice_output_dir = _load_invoicing_config(ctx)
        assert invoice_output_dir.is_absolute()

    def test_accounting_path_dot_resolves_to_data_dir(self, tmp_path):
        """accounting_path='.' should resolve to data_dir itself."""
        from istota.money.cli import _load_invoicing_config
        ctx = self._make_config(tmp_path, accounting_path=".")
        _, accounting_path, _ = _load_invoicing_config(ctx)
        assert accounting_path == ctx.data_dir / "."

    def test_fallback_without_data_dir_uses_resolve(self, tmp_path):
        """When data_dir is None, paths should still be absolute via resolve()."""
        from istota.money.cli import _load_invoicing_config, Context
        from istota.money import config_store
        from istota.money.core.models import CompanyConfig, InvoicingConfig
        db_path = tmp_path / "money.db"
        config_store.init_db(db_path)
        config_store.save_invoicing(db_path, InvoicingConfig(
            accounting_path=".", invoice_output="invoices/out",
            next_invoice_number=1,
            company=CompanyConfig(name="Co", key="co"),
            clients={}, services={},
            companies={"co": CompanyConfig(name="Co", key="co")},
            default_entity="co",
        ))
        ctx = Context()
        ctx.data_dir = None
        ctx.db_path = db_path
        _, accounting_path, invoice_output_dir = _load_invoicing_config(ctx)
        assert accounting_path.is_absolute()
        assert invoice_output_dir.is_absolute()


class TestGenerateInvoicesPdfOutputDir:
    """generate_invoices_for_period should use invoice_output_dir when provided."""

    def test_pdf_written_to_invoice_output_dir(self, tmp_path):
        """PDF should be written under invoice_output_dir, not under accounting_path."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        accounting_dir = tmp_path / "accounting"
        accounting_dir.mkdir()
        output_dir = tmp_path / "data" / "invoices" / "out"

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            'accounting_path = "accounting"\n'
            'invoice_output = "invoices/out"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 100\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        config = parse_invoicing_config(config_file)

        add_work_entry(data_dir, "2026-03-01", "acme", "dev", qty=4)

        _skip_unless_weasyprint()

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=accounting_dir, data_dir=data_dir,
            invoice_output_dir=output_dir,
        )
        assert len(results) == 1
        pdf_path = Path(results[0]["file"])
        # PDF must be under the provided output_dir, not under accounting_dir
        assert str(pdf_path).startswith(str(output_dir))
        assert pdf_path.exists()

    def test_fallback_to_accounting_path_when_no_output_dir(self, tmp_path):
        """Without invoice_output_dir, falls back to accounting_path / invoice_output."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 100\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        config = parse_invoicing_config(config_file)

        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=4)

        _skip_unless_weasyprint()

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            # invoice_output_dir not passed — fallback
        )
        assert len(results) == 1
        pdf_path = Path(results[0]["file"])
        assert str(pdf_path).startswith(str(tmp_path / "invoices"))


class TestCheckScheduledInvoices:
    """Tests for the scheduled invoice generation logic."""

    def _make_config(self, tmp_path, schedule="monthly", day=15):
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            f'[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            f'[clients.acme.invoicing]\nschedule = "{schedule}"\nday = {day}\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        return config_file

    def _make_db(self, tmp_path):
        import sqlite3
        from istota.money.db import init_db
        db_path = tmp_path / "money.db"
        init_db(db_path)
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def test_returns_due_clients_on_schedule_day(self, tmp_path):
        from istota.money.core.invoicing import check_scheduled_invoices

        config_file = self._make_config(tmp_path, day=15)
        config = parse_invoicing_config(config_file)
        conn = self._make_db(tmp_path)

        result = check_scheduled_invoices(config, conn, today=date(2026, 3, 15))
        assert result == ["acme"]

    def test_returns_empty_when_not_schedule_day(self, tmp_path):
        from istota.money.core.invoicing import check_scheduled_invoices

        config_file = self._make_config(tmp_path, day=15)
        config = parse_invoicing_config(config_file)
        conn = self._make_db(tmp_path)

        result = check_scheduled_invoices(config, conn, today=date(2026, 3, 14))
        assert result == []

    def test_skips_on_demand_clients(self, tmp_path):
        from istota.money.core.invoicing import check_scheduled_invoices

        config_file = self._make_config(tmp_path, schedule="on-demand", day=15)
        config = parse_invoicing_config(config_file)
        conn = self._make_db(tmp_path)

        result = check_scheduled_invoices(config, conn, today=date(2026, 3, 15))
        assert result == []

    def test_skips_already_generated_this_month(self, tmp_path):
        from istota.money.core.invoicing import check_scheduled_invoices

        config_file = self._make_config(tmp_path, day=15)
        config = parse_invoicing_config(config_file)
        conn = self._make_db(tmp_path)

        # Simulate generation earlier this month
        conn.execute(
            "INSERT INTO invoice_schedule_state (client_key, last_generation_at) VALUES (?, ?)",
            ("acme", "2026-03-15T06:00:00"),
        )
        conn.commit()

        result = check_scheduled_invoices(config, conn, today=date(2026, 3, 15))
        assert result == []

    def test_generates_again_next_month(self, tmp_path):
        from istota.money.core.invoicing import check_scheduled_invoices

        config_file = self._make_config(tmp_path, day=15)
        config = parse_invoicing_config(config_file)
        conn = self._make_db(tmp_path)

        # Last generated in February
        conn.execute(
            "INSERT INTO invoice_schedule_state (client_key, last_generation_at) VALUES (?, ?)",
            ("acme", "2026-02-15T06:00:00"),
        )
        conn.commit()

        result = check_scheduled_invoices(config, conn, today=date(2026, 3, 15))
        assert result == ["acme"]

    def test_catches_up_if_past_schedule_day(self, tmp_path):
        """If the cron missed the exact day, still generate later in the month."""
        from istota.money.core.invoicing import check_scheduled_invoices

        config_file = self._make_config(tmp_path, day=15)
        config = parse_invoicing_config(config_file)
        conn = self._make_db(tmp_path)

        # It's the 20th, no generation happened this month
        result = check_scheduled_invoices(config, conn, today=date(2026, 3, 20))
        assert result == ["acme"]

    def test_does_not_fire_before_schedule_day(self, tmp_path):
        """Before the schedule day, don't generate even if no generation this month."""
        from istota.money.core.invoicing import check_scheduled_invoices

        config_file = self._make_config(tmp_path, day=15)
        config = parse_invoicing_config(config_file)
        conn = self._make_db(tmp_path)

        result = check_scheduled_invoices(config, conn, today=date(2026, 3, 10))
        assert result == []

    def test_schedule_day_end_of_month_clamped(self, tmp_path):
        """Schedule day 31 should fire on the last day of shorter months."""
        from istota.money.core.invoicing import check_scheduled_invoices

        config_file = self._make_config(tmp_path, day=31)
        config = parse_invoicing_config(config_file)
        conn = self._make_db(tmp_path)

        # February 28 (non-leap) — last day, should fire
        result = check_scheduled_invoices(config, conn, today=date(2026, 2, 28))
        assert result == ["acme"]

    def test_multiple_clients_mixed(self, tmp_path):
        """Multiple clients: only due ones returned."""
        from istota.money.core.invoicing import check_scheduled_invoices

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme"\nterms = 30\n\n'
            '[clients.acme.invoicing]\nschedule = "monthly"\nday = 15\n\n'
            '[clients.beta]\nname = "Beta"\nterms = 30\n\n'
            '[clients.beta.invoicing]\nschedule = "monthly"\nday = 1\n\n'
            '[clients.gamma]\nname = "Gamma"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 150\n'
        )
        config = parse_invoicing_config(config_file)
        conn = self._make_db(tmp_path)

        result = check_scheduled_invoices(config, conn, today=date(2026, 3, 15))
        assert "acme" in result
        assert "beta" in result  # past day 1, catch-up
        assert "gamma" not in result  # on-demand


class TestNextInvoiceNumberDerivation:
    """The starting invoice number must never collide with an already-issued one.

    Regression for the DB-migration counter drift: the counter is loaded from
    the DB but historically persisted only to a (now-unread) TOML file, so it
    froze while real invoices marched ahead. Deriving the start defensively
    from the highest existing invoice self-heals that drift and also prevents
    collisions when several clients are generated in one run.
    """

    def test_highest_existing_invoice_number_empty(self, tmp_path):
        from istota.money.core.invoicing import highest_existing_invoice_number

        assert highest_existing_invoice_number(tmp_path) == 0

    def test_highest_existing_invoice_number_reads_work_entries(self, tmp_path):
        from istota.money.core.invoicing import highest_existing_invoice_number
        from istota.money.work import add_work_entry

        add_work_entry(tmp_path, "2026-05-01", "acme", "dev", qty=1, invoice="INV-000236")
        add_work_entry(tmp_path, "2026-05-01", "acme", "dev", qty=1, invoice="INV-000238")
        add_work_entry(tmp_path, "2026-05-01", "acme", "dev", qty=1)  # uninvoiced

        assert highest_existing_invoice_number(tmp_path) == 238

    def test_generate_starts_above_highest_existing_when_counter_lags(self, tmp_path):
        """Counter says 236 but invoices 236-238 already exist: start at 239."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 236\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme Inc"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 150\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        config = parse_invoicing_config(config_file)

        # Already-issued invoices, counter never advanced past 236
        add_work_entry(tmp_path, "2026-05-01", "acme", "dev", qty=1, invoice="INV-000236")
        add_work_entry(tmp_path, "2026-05-01", "acme", "dev", qty=1, invoice="INV-000237")
        add_work_entry(tmp_path, "2026-05-01", "acme", "dev", qty=1, invoice="INV-000238")
        # New uninvoiced work
        add_work_entry(tmp_path, "2026-06-15", "acme", "dev", qty=8)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert len(results) == 1
        assert results[0]["invoice_number"] == "INV-000239"

    def test_generate_uses_counter_when_ahead_of_existing(self, tmp_path):
        """When the counter leads the ledger, honor the counter."""
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 500\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme Inc"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 150\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        config = parse_invoicing_config(config_file)
        add_work_entry(tmp_path, "2026-05-01", "acme", "dev", qty=1, invoice="INV-000238")
        add_work_entry(tmp_path, "2026-06-15", "acme", "dev", qty=8)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
            dry_run=True,
        )
        assert results[0]["invoice_number"] == "INV-000500"


class TestCounterPersistenceBackend:
    """The advanced counter must land in whichever backend the config came from."""

    def _seed_db(self, tmp_path, next_number):
        from istota.money import config_store

        db_path = tmp_path / "money.db"
        config_store.init_db(db_path)
        # has_invoicing_data() gates DB routing on collection tables, so seed a
        # company (matching the in-istota state) plus the counter scalar.
        cfg = InvoicingConfig(
            accounting_path="", invoice_output="invoices/generated",
            next_invoice_number=next_number,
            company=CompanyConfig(name="My Co", key="myco"),
            clients={}, services={},
            companies={"myco": CompanyConfig(name="My Co", key="myco")},
            default_entity="myco",
        )
        config_store.save_invoicing(db_path, cfg)
        return db_path

    def test_persist_writes_db_when_db_backed(self, tmp_path):
        from istota.money import config_store
        from istota.money.core.invoicing import persist_next_invoice_number

        db_path = self._seed_db(tmp_path, 236)

        persist_next_invoice_number(240, db_path=db_path, config_path=None)

        assert config_store.load_invoicing(db_path).next_invoice_number == 240

    def test_persist_falls_back_to_toml_without_db(self, tmp_path):
        from istota.money.core.invoicing import persist_next_invoice_number

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text('next_invoice_number = 1\n')

        persist_next_invoice_number(7, db_path=None, config_path=config_file)

        assert "next_invoice_number = 7" in config_file.read_text()

    def test_persist_prefers_db_over_toml_when_both_present(self, tmp_path):
        from istota.money import config_store
        from istota.money.core.invoicing import persist_next_invoice_number

        db_path = self._seed_db(tmp_path, 1)
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text('next_invoice_number = 1\n')

        persist_next_invoice_number(9, db_path=db_path, config_path=config_file)

        assert config_store.load_invoicing(db_path).next_invoice_number == 9
        # Stale TOML left untouched — the DB is the source of truth
        assert "next_invoice_number = 1" in config_file.read_text()


class TestSetNextInvoiceNumber:
    def test_round_trip(self, tmp_path):
        from istota.money import config_store

        db_path = tmp_path / "money.db"
        config_store.init_db(db_path)
        config_store.set_next_invoice_number(db_path, 239)

        assert config_store.load_invoicing(db_path).next_invoice_number == 239


class TestInvoiceNumberStampingIsUidAddressed:
    """Invoice numbers must be stamped by uid, not by display index.

    ``generate_invoices_for_period`` reads uninvoiced entries outside any
    lock, renders PDFs (seconds), then stamps. Display indices shift whenever
    another writer — the web Work tab above all — inserts an earlier-dated
    entry in that window, so an index-addressed stamp lands on the wrong row:
    one client's entry gets another's invoice number, and the entry actually
    on the rendered PDF stays uninvoiced and gets billed again next run.
    """

    def _config(self, tmp_path):
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        return config_file

    def test_concurrent_insert_does_not_misstamp(self, tmp_path, monkeypatch):
        from istota.money.core import invoicing as invoicing_mod
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry, load_work_entries

        config_file = self._config(tmp_path)
        config = parse_invoicing_config(config_file)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)

        def fake_pdf(html, output_path, **kwargs):
            # Simulates the web Work tab adding a backdated entry while the
            # PDF renders — every display index after it shifts by one.
            add_work_entry(tmp_path, "2026-03-01", "hooli", "dev", qty=1)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"%PDF-1.4")

        monkeypatch.setattr(invoicing_mod, "generate_invoice_html", lambda *a, **k: "<html></html>")
        monkeypatch.setattr(invoicing_mod, "generate_invoice_pdf", fake_pdf)

        results = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
        )
        assert len(results) == 1

        by_client = {e.client: e for e in load_work_entries(tmp_path)}
        assert by_client["acme"].invoice == "INV-000001"
        assert by_client["hooli"].invoice == ""

    def test_entry_invoiced_mid_render_is_not_restamped(self, tmp_path, monkeypatch):
        from istota.money.core import invoicing as invoicing_mod
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import (
            add_work_entry,
            assign_invoice_number_by_uids,
            load_work_entries,
        )

        config_file = self._config(tmp_path)
        config = parse_invoicing_config(config_file)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)
        uid = load_work_entries(tmp_path)[0].uid

        def fake_pdf(html, output_path, **kwargs):
            assign_invoice_number_by_uids(tmp_path, [uid], "INV-000999")
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"%PDF-1.4")

        monkeypatch.setattr(invoicing_mod, "generate_invoice_html", lambda *a, **k: "<html></html>")
        monkeypatch.setattr(invoicing_mod, "generate_invoice_pdf", fake_pdf)

        # The active-line index refuses the second invoice, the transaction
        # rolls back, and the PDF rendered for it is removed.
        with pytest.raises(invoicing_mod.InvoiceRecordError, match="INV-000001"):
            generate_invoices_for_period(
                config=config, config_path=config_file,
                accounting_path=tmp_path, data_dir=tmp_path,
            )
        assert load_work_entries(tmp_path)[0].invoice == "INV-000999"
        assert list((tmp_path / "invoices").rglob("*.pdf")) == []


class TestTransactionalGeneration:
    """An invoice and its lines are one transaction, with its PDF before it."""

    def _setup(self, tmp_path, monkeypatch, *, schedule="on-demand"):
        from istota.money.core import invoicing as invoicing_mod

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            f'[clients.acme]\nname = "Acme Corp"\nterms = 30\n'
            f'[clients.acme.invoicing]\nschedule = "{schedule}"\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150\ntype = "hours"\n'
        )

        def fake_pdf(html, output_path, **kwargs):
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"%PDF-1.4")

        monkeypatch.setattr(invoicing_mod, "generate_invoice_html", lambda *a, **k: "<html></html>")
        monkeypatch.setattr(invoicing_mod, "generate_invoice_pdf", fake_pdf)
        return config_file, parse_invoicing_config(config_file)

    def _generate(self, tmp_path, config_file, config, **kwargs):
        from istota.money.core.invoicing import generate_invoices_for_period

        return generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path, **kwargs,
        )

    def test_records_the_invoice_row_with_its_total_and_pdf(self, tmp_path, monkeypatch):
        from istota.money.work import add_work_entry, list_invoices, load_work_entries

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)
        add_work_entry(tmp_path, "2026-03-11", "acme", "dev", qty=2)

        (result,) = self._generate(tmp_path, config_file, config)

        (record,) = list_invoices(tmp_path)
        assert record.number == "INV-000001" == result["invoice_number"]
        assert record.client == "acme"
        assert record.status == "open"
        assert record.total == 1500.0
        assert record.issue_date == date.today()
        assert record.pdf_path == result["file"]
        assert sorted(record.entry_uids) == sorted(e.uid for e in load_work_entries(tmp_path))
        assert {e.invoice for e in load_work_entries(tmp_path)} == {"INV-000001"}
        assert record.income_lines == {"Income:Dev": 1500.0}
        assert round(sum(record.income_lines.values()), 2) == record.total

    def test_a_commit_failure_removes_the_rendered_pdf(self, tmp_path, monkeypatch):
        from istota.money import work
        from istota.money.core import invoicing as invoicing_mod
        from istota.money.work import add_work_entry, list_invoices, load_work_entries

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)

        def failing_create(conn, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(work, "create_invoice", failing_create)

        with pytest.raises(invoicing_mod.InvoiceRecordError, match="disk I/O error"):
            self._generate(tmp_path, config_file, config)

        assert list((tmp_path / "invoices").rglob("*.pdf")) == []
        assert list_invoices(tmp_path) == []
        assert load_work_entries(tmp_path)[0].invoice == ""
        assert parse_invoicing_config(config_file).next_invoice_number == 1

    def test_schedule_state_is_written_with_the_invoice(self, tmp_path, monkeypatch):
        from istota.money import db
        from istota.money.work import add_work_entry, db_path_for

        config_file, config = self._setup(tmp_path, monkeypatch, schedule="monthly")
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)

        self._generate(tmp_path, config_file, config, record_schedule=True)

        with db.get_db(db_path_for(tmp_path)) as conn:
            state = db.get_invoice_schedule_state(conn, "acme")
        assert state is not None and state.last_generation_at

    def test_schedule_state_rolls_back_with_a_failed_invoice(self, tmp_path, monkeypatch):
        from istota.money import db
        from istota.money.core import invoicing as invoicing_mod
        from istota.money.work import add_work_entry, db_path_for

        config_file, config = self._setup(tmp_path, monkeypatch, schedule="monthly")
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)

        def failing_schedule(conn, client_key):
            db.set_invoice_schedule_generation(conn, client_key)
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(db, "set_invoice_schedule_generation", failing_schedule)
        with pytest.raises(invoicing_mod.InvoiceRecordError):
            self._generate(tmp_path, config_file, config, record_schedule=True)

        monkeypatch.undo()
        with db.get_db(db_path_for(tmp_path)) as conn:
            assert db.get_invoice_schedule_state(conn, "acme") is None
            assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0

    def test_the_next_number_skips_a_voided_number(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import highest_existing_invoice_number
        from istota.money.work import add_work_entry, void_invoice

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)
        self._generate(tmp_path, config_file, config)
        void_invoice(tmp_path, "INV-000001")
        assert highest_existing_invoice_number(tmp_path) == 1

        # The counter in the config is behind on purpose: the invoices table wins.
        config.next_invoice_number = 1
        (result,) = self._generate(tmp_path, config_file, config)
        assert result["invoice_number"] == "INV-000002"

    def test_the_index_rejects_a_second_active_line(self, tmp_path):
        from istota.money.work import (
            add_work_entry, create_invoice, load_work_entries, write_transaction,
        )

        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)
        uid = load_work_entries(tmp_path)[0].uid
        with write_transaction(tmp_path) as conn:
            create_invoice(
                conn, number="INV-000001", client="acme", entity="default", group_name="",
                issue_date=date(2026, 3, 31), total=1200, entry_uids=[uid], pdf_path="",
            )
        with pytest.raises(sqlite3.IntegrityError):
            with write_transaction(tmp_path) as conn:
                create_invoice(
                    conn, number="INV-000002", client="acme", entity="default", group_name="",
                    issue_date=date(2026, 3, 31), total=1200, entry_uids=[uid], pdf_path="",
                )
        assert load_work_entries(tmp_path)[0].invoice == "INV-000001"


class TestSeparateAndNamedEntries:
    """#754: a flagged entry is invoiced alone, and ``entry_uids`` bills exactly those."""

    def _setup(self, tmp_path, monkeypatch):
        return TestTransactionalGeneration()._setup(tmp_path, monkeypatch)

    def _generate(self, tmp_path, config_file, config, **kwargs):
        from istota.money.core.invoicing import generate_invoices_for_period

        return generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path, **kwargs,
        )

    def _uids(self, tmp_path):
        from istota.money.work import load_work_entries

        return {e.description: e.uid for e in load_work_entries(tmp_path)}

    def test_a_flagged_entry_gets_its_own_invoice(self, tmp_path, monkeypatch):
        from istota.money.work import add_work_entry, list_invoices

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8, description="a", separate=True)
        add_work_entry(tmp_path, "2026-03-11", "acme", "dev", qty=2, description="b")
        uids = self._uids(tmp_path)

        results = self._generate(tmp_path, config_file, config)

        assert len(results) == 2
        by_entries = {tuple(r.entry_uids): r for r in list_invoices(tmp_path)}
        assert by_entries[(uids["a"],)].total == 1200.0
        assert by_entries[(uids["a"],)].group_name == "dev"
        assert by_entries[(uids["b"],)].total == 300.0

    def test_two_unflagged_same_service_entries_stay_combined(self, tmp_path, monkeypatch):
        from istota.money.work import add_work_entry, list_invoices

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8, description="a")
        add_work_entry(tmp_path, "2026-03-11", "acme", "dev", qty=2, description="b")

        (result,) = self._generate(tmp_path, config_file, config)

        (record,) = list_invoices(tmp_path)
        assert record.total == 1500.0 == result["total"]
        assert len(record.entry_uids) == 2

    def test_one_named_entry_is_billed_alone(self, tmp_path, monkeypatch):
        from istota.money.work import add_work_entry, list_invoices, load_work_entries

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8, description="a")
        add_work_entry(tmp_path, "2026-03-11", "acme", "dev", qty=2, description="b")
        uids = self._uids(tmp_path)

        (result,) = self._generate(tmp_path, config_file, config, entry_uids=[uids["b"]])

        (record,) = list_invoices(tmp_path)
        assert record.entry_uids == [uids["b"]]
        assert result["total"] == 300.0
        invoiced = {e.description: e.invoice for e in load_work_entries(tmp_path)}
        assert invoiced == {"a": "", "b": "INV-000001"}

    def test_two_named_same_service_entries_share_one_invoice(self, tmp_path, monkeypatch):
        from istota.money.work import add_work_entry, list_invoices

        config_file, config = self._setup(tmp_path, monkeypatch)
        for name in ("a", "b", "c"):
            add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=1, description=name)
        uids = self._uids(tmp_path)

        results = self._generate(
            tmp_path, config_file, config, entry_uids=[uids["a"], uids["c"]],
        )

        assert len(results) == 1
        (record,) = list_invoices(tmp_path)
        assert sorted(record.entry_uids) == sorted([uids["a"], uids["c"]])

    def test_named_entries_ignore_the_period(self, tmp_path, monkeypatch):
        from istota.money.work import add_work_entry

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-05-10", "acme", "dev", qty=1, description="may")
        uids = self._uids(tmp_path)

        results = self._generate(
            tmp_path, config_file, config, period="2026-03", entry_uids=[uids["may"]],
        )
        assert len(results) == 1

    def test_an_unknown_uid_errors_and_writes_nothing(self, tmp_path, monkeypatch):
        from istota.money.work import add_work_entry, list_invoices

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8, description="a")
        uids = self._uids(tmp_path)

        with pytest.raises(ValueError, match="no-such-uid"):
            self._generate(tmp_path, config_file, config, entry_uids=[uids["a"], "no-such-uid"])

        assert list_invoices(tmp_path) == []
        assert not (tmp_path / "invoices").exists()
        assert parse_invoicing_config(config_file).next_invoice_number == 1

    def test_an_invoiced_uid_errors_and_writes_nothing(self, tmp_path, monkeypatch):
        from istota.money.work import add_work_entry, list_invoices

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8, description="a")
        add_work_entry(tmp_path, "2026-03-11", "acme", "dev", qty=2, description="b")
        uids = self._uids(tmp_path)
        self._generate(tmp_path, config_file, config, entry_uids=[uids["a"]])

        with pytest.raises(ValueError, match="already invoiced"):
            self._generate(tmp_path, config_file, config, entry_uids=[uids["b"], uids["a"]])

        assert [r.number for r in list_invoices(tmp_path)] == ["INV-000001"]
        assert len(list((tmp_path / "invoices").rglob("*.pdf"))) == 1


class TestVoidWithCleanup:
    """#755: the void core the CLI and the web route share."""

    def _setup(self, tmp_path, monkeypatch):
        return TestTransactionalGeneration()._setup(tmp_path, monkeypatch)

    def _issue(self, tmp_path, monkeypatch, *, qty=8):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=qty)
        (result,) = generate_invoices_for_period(
            config=config, config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path,
        )
        return Path(result["file"])

    def _void(self, tmp_path, number="INV-000001", **kwargs):
        from istota.money.core.invoicing import void_invoice_with_cleanup

        return void_invoice_with_cleanup(
            tmp_path, number, invoice_output_dir=tmp_path / "invoices", **kwargs,
        )

    def test_a_kept_pdf_is_renamed_void_and_still_found(self, tmp_path, monkeypatch):
        from istota.money.work import get_invoice

        pdf = self._issue(tmp_path, monkeypatch)
        result = self._void(tmp_path, reason="wrong client")

        renamed = pdf.with_name(f"{pdf.stem}-VOID.pdf")
        assert not pdf.exists()
        assert renamed.read_bytes() == b"%PDF-1.4"
        assert renamed.name.startswith("Invoice-000001-") and renamed.name.endswith("-VOID.pdf")
        record = get_invoice(tmp_path, "INV-000001")
        assert record.pdf_path == str(renamed) == result["pdf_path"]
        assert record.status == "voided"
        assert record.void_reason == "wrong client"
        assert result["entries_voided"] == 1
        assert result["was_paid"] is False
        assert find_invoice_pdf(tmp_path / "invoices", "INV-000001") == renamed

    def test_delete_pdf_removes_the_file_and_empties_the_path(self, tmp_path, monkeypatch):
        from istota.money.work import get_invoice

        pdf = self._issue(tmp_path, monkeypatch)
        result = self._void(tmp_path, delete_pdf=True)

        assert result["pdf_deleted"] is True
        assert list((tmp_path / "invoices").rglob("*.pdf")) == []
        assert get_invoice(tmp_path, "INV-000001").pdf_path == ""
        assert not pdf.exists()

    def test_overdue_state_is_cleared_in_the_same_transaction(self, tmp_path, monkeypatch):
        from istota.money import db
        from istota.money.work import db_path_for

        self._issue(tmp_path, monkeypatch)
        with db.get_db(db_path_for(tmp_path)) as conn:
            db.mark_invoice_overdue_notified(conn, "INV-000001")
        result = self._void(tmp_path)

        assert result["db_cleanup"] == {"overdue_notifications_cleared": 1}
        with db.get_db(db_path_for(tmp_path)) as conn:
            assert db.get_notified_overdue_invoices(conn) == set()

    def test_a_failed_rename_rolls_the_void_back(self, tmp_path, monkeypatch):
        from istota.money.work import get_invoice, load_work_entries

        pdf = self._issue(tmp_path, monkeypatch)

        def refuse(*args, **kwargs):
            raise OSError("read-only file system")

        monkeypatch.setattr("istota.money.invoice_files.os.rename", refuse)
        with pytest.raises(OSError, match="read-only"):
            self._void(tmp_path)
        monkeypatch.undo()

        assert pdf.exists()
        record = get_invoice(tmp_path, "INV-000001")
        assert record.status == "open"
        assert record.pdf_path == str(pdf)
        assert load_work_entries(tmp_path)[0].invoice == "INV-000001"

    def test_a_refused_void_touches_no_file(self, tmp_path, monkeypatch):
        from istota.money.work import VoidError, mark_paid

        pdf = self._issue(tmp_path, monkeypatch)
        mark_paid(tmp_path, "INV-000001", "2026-04-15")
        with pytest.raises(VoidError) as raised:
            self._void(tmp_path, delete_pdf=True)
        assert raised.value.code == "paid"
        assert pdf.exists()

    def test_a_paid_invoice_voids_with_force(self, tmp_path, monkeypatch):
        from istota.money.work import get_invoice, mark_paid

        self._issue(tmp_path, monkeypatch)
        mark_paid(tmp_path, "INV-000001", "2026-04-15")
        result = self._void(tmp_path, force=True)
        assert result["was_paid"] is True
        assert get_invoice(tmp_path, "INV-000001").was_paid is True

    def test_an_invoice_with_no_pdf_voids(self, tmp_path, monkeypatch):
        from istota.money.work import get_invoice

        pdf = self._issue(tmp_path, monkeypatch)
        pdf.unlink()
        result = self._void(tmp_path, delete_pdf=True)
        assert result["pdf_deleted"] is False
        assert get_invoice(tmp_path, "INV-000001").status == "voided"


class TestCreateManualInvoice:
    """The manual-invoice core shared by ``invoice create`` and the web route."""

    def _create(self, tmp_path, monkeypatch, lines, **kwargs):
        from istota.money.core.invoicing import create_manual_invoice

        config_file, config = TestTransactionalGeneration()._setup(tmp_path, monkeypatch)
        return create_manual_invoice(
            config=config, data_dir=tmp_path, accounting_path=tmp_path,
            invoice_output_dir=tmp_path / "invoices", client_key="acme",
            lines=lines, config_path=config_file, **kwargs,
        ), config_file

    def test_stores_the_invoice_with_its_total(self, tmp_path, monkeypatch):
        from istota.money.work import get_invoice, load_work_entries

        result, config_file = self._create(tmp_path, monkeypatch, [
            {"service": "dev", "qty": 2, "description": "Fix"},
            {"description": "Travel", "amount": 300},
        ])

        assert result["invoice_number"] == "INV-000001"
        assert result["total"] == 600.0
        record = get_invoice(tmp_path, "INV-000001")
        assert record.manual is True
        assert record.total == 600.0
        assert record.income_lines == {"Income:Dev": 300.0, "Income:Services": 300.0}
        assert record.pdf_path == result["file"]
        assert Path(result["file"]).exists()
        assert sorted(record.entry_uids) == sorted(result["entry_uids"])
        services = sorted(e.service for e in load_work_entries(tmp_path))
        assert services == ["_manual", "dev"]
        assert parse_invoicing_config(config_file).next_invoice_number == 2

    @pytest.mark.parametrize("lines, message", [
        ([], "No line items"),
        ([{"service": "nope", "qty": 1}], "Service 'nope' not found"),
        ([{"description": "Travel"}], "amount"),
        ([{"description": "Travel", "amount": "lots"}], "amount"),
        ([{"description": "Travel", "amount": float("nan")}], "amount"),
    ])
    def test_a_bad_line_is_refused_before_anything_is_written(
        self, tmp_path, monkeypatch, lines, message,
    ):
        from istota.money.work import list_invoices, load_work_entries

        with pytest.raises(ValueError, match=message):
            self._create(tmp_path, monkeypatch, lines)
        assert list_invoices(tmp_path) == []
        assert load_work_entries(tmp_path) == []
        assert list((tmp_path / "invoices").rglob("*.pdf")) == []

    def test_an_unknown_client_is_refused(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import create_manual_invoice

        _, config = TestTransactionalGeneration()._setup(tmp_path, monkeypatch)
        with pytest.raises(ValueError, match="Client 'globex' not found"):
            create_manual_invoice(
                config=config, data_dir=tmp_path, accounting_path=tmp_path,
                invoice_output_dir=tmp_path / "invoices", client_key="globex",
                lines=[{"description": "x", "amount": 1}],
            )


class TestConcurrentIssuers:
    """Two issuers in different processes must never overwrite or delete each
    other's PDF: one holds the store's issuing lock from number to commit, and
    a PDF is published under its name only if nothing is there yet."""

    def _setup(self, tmp_path, monkeypatch):
        from istota.money.core import invoicing as invoicing_mod

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\nnext_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme"\nterms = 30\n\n'
            '[clients.beta]\nname = "Beta"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 150\ntype = "hours"\n'
        )

        # The real publish step runs; only WeasyPrint is stood in for.
        from tests.support import weasyprint_stub

        weasyprint_stub.install(monkeypatch, render=lambda string: string.encode())
        monkeypatch.setattr(
            invoicing_mod, "generate_invoice_html",
            lambda invoice, **k: f"PDF for {invoice.client.name}",
        )
        return config_file, parse_invoicing_config(config_file)

    def _generate(self, tmp_path, config_file, config, client):
        from istota.money.core.invoicing import generate_invoices_for_period

        return generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, client_filter=client,
        )

    def test_a_stale_number_does_not_touch_the_winners_pdf(self, tmp_path, monkeypatch):
        from istota.money.core import invoicing as invoicing_mod
        from istota.money.work import add_work_entry, get_invoice, list_invoices

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=1)
        add_work_entry(tmp_path, "2026-03-10", "beta", "dev", qty=2)
        (first,) = self._generate(tmp_path, config_file, config, "acme")
        pdf = Path(first["file"])

        # The second issuer read the highest number before the first committed.
        monkeypatch.setattr(invoicing_mod, "highest_existing_invoice_number", lambda d, **k: 0)
        with pytest.raises(invoicing_mod.InvoiceRecordError, match="INV-000001"):
            self._generate(tmp_path, config_file, config, "beta")

        assert pdf.read_text() == "PDF for Acme"
        assert Path(get_invoice(tmp_path, "INV-000001").pdf_path).is_file()
        assert [r.client for r in list_invoices(tmp_path)] == ["acme"]
        assert [p.name for p in pdf.parent.iterdir()] == [pdf.name]

    def test_publishing_never_replaces_a_pdf(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoice_pdf

        self._setup(tmp_path, monkeypatch)
        pdf = tmp_path / "invoices" / "2026" / "Invoice-000001-03_10_2026.pdf"
        generate_invoice_pdf("first", pdf, root=tmp_path)
        with pytest.raises(FileExistsError):
            generate_invoice_pdf("second", pdf, root=tmp_path)
        assert pdf.read_text() == "first"
        assert [p.name for p in pdf.parent.iterdir()] == [pdf.name]

    def test_generation_issues_on_a_mount_that_renumbers_on_rename(self, tmp_path, monkeypatch):
        # ISSUE-972: on rclone every publish was refused after the PDF was in
        # place, so the run failed and left a PDF holding the next number.
        from istota.money.work import add_work_entry, get_invoice
        from tests.support import rclone_like

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=1)
        rclone_like.install(monkeypatch)

        (result,) = self._generate(tmp_path, config_file, config, "acme")

        pdf = Path(result["file"])
        assert pdf.read_text() == "PDF for Acme"
        assert get_invoice(tmp_path, "INV-000001").pdf_path == str(pdf)
        assert [p.name for p in pdf.parent.iterdir()] == [pdf.name]

    def test_an_unrecorded_pdf_at_the_name_is_named_as_an_orphan(self, tmp_path, monkeypatch):
        from istota.money.core import invoicing as invoicing_mod
        from istota.money.work import add_work_entry, list_invoices

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=1)
        today = date.today()
        orphan = (
            tmp_path / "invoices" / str(today.year)
            / f"Invoice-000001-{today.strftime('%m_%d_%Y')}.pdf"
        )
        orphan.parent.mkdir(parents=True)
        orphan.write_text("left by an interrupted run")

        with pytest.raises(invoicing_mod.InvoiceRecordError) as exc:
            self._generate(tmp_path, config_file, config, "acme")

        message = str(exc.value)
        assert str(orphan) in message
        assert "no invoice record" in message
        assert orphan.read_text() == "left by an interrupted run"
        assert list_invoices(tmp_path) == []

    def test_a_stale_manual_number_does_not_touch_the_winners_pdf(self, tmp_path, monkeypatch):
        from istota.money.core import invoicing as invoicing_mod
        from istota.money.core.invoicing import create_manual_invoice

        config_file, config = self._setup(tmp_path, monkeypatch)

        def create(client):
            return create_manual_invoice(
                config=config, data_dir=tmp_path, accounting_path=tmp_path,
                invoice_output_dir=tmp_path / "invoices", client_key=client,
                lines=[{"description": "x", "amount": 10}], config_path=config_file,
            )

        pdf = Path(create("acme")["file"])
        monkeypatch.setattr(invoicing_mod, "highest_existing_invoice_number", lambda d, **k: 0)
        config.next_invoice_number = 1
        with pytest.raises(invoicing_mod.InvoiceRecordError, match="INV-000001"):
            create("beta")
        assert pdf.read_text() == "PDF for Acme"

    def test_generation_holds_the_issuing_lock_while_it_renders(self, tmp_path, monkeypatch):
        import threading

        from istota.money.core import invoicing as invoicing_mod
        from istota.money.work import add_work_entry

        config_file, config = self._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=1)
        seen = []
        real_pdf = invoicing_mod.generate_invoice_pdf

        def probing_pdf(html_text, output_path, **kwargs):
            # Another issuer (its own descriptor, as another process would be)
            # must not get the lock while this one renders.
            def other():
                try:
                    with invoicing_mod.invoice_issue_lock(tmp_path, timeout_seconds=0.2):
                        seen.append("acquired")
                except invoicing_mod.InvoiceIssueBusy:
                    seen.append("busy")

            thread = threading.Thread(target=other)
            thread.start()
            thread.join()
            real_pdf(html_text, output_path, **kwargs)

        monkeypatch.setattr(invoicing_mod, "generate_invoice_pdf", probing_pdf)
        self._generate(tmp_path, config_file, config, "acme")
        assert seen == ["busy"]
        with invoicing_mod.invoice_issue_lock(tmp_path, timeout_seconds=0.2):
            pass

    def test_manual_creation_holds_the_issuing_lock(self, tmp_path, monkeypatch):
        import threading

        from istota.money.core import invoicing as invoicing_mod
        from istota.money.core.invoicing import create_manual_invoice

        config_file, config = self._setup(tmp_path, monkeypatch)
        held = threading.Event()
        release = threading.Event()

        def holder():
            with invoicing_mod.invoice_issue_lock(tmp_path):
                held.set()
                release.wait(5)

        thread = threading.Thread(target=holder)
        thread.start()
        held.wait(5)
        try:
            with pytest.raises(invoicing_mod.InvoiceIssueBusy):
                with invoicing_mod.invoice_issue_lock(tmp_path, timeout_seconds=0.2):
                    pass
            real_lock = invoicing_mod.invoice_issue_lock
            monkeypatch.setattr(
                invoicing_mod, "invoice_issue_lock",
                lambda d, **k: real_lock(d, timeout_seconds=0.2),
            )
            with pytest.raises(invoicing_mod.InvoiceIssueBusy):
                create_manual_invoice(
                    config=config, data_dir=tmp_path, accounting_path=tmp_path,
                    invoice_output_dir=tmp_path / "invoices", client_key="acme",
                    lines=[{"description": "x", "amount": 10}], config_path=config_file,
                )
        finally:
            release.set()
            thread.join()
        assert not (tmp_path / "invoices").exists()


class TestInvoiceHtmlEscaping:
    """Names, addresses and descriptions are user input — typed into the CLI
    once, and into a browser form since. An unescaped `&` in a company name is
    enough to garble the rendered PDF; a stray tag is enough to restyle it."""

    def _invoice(self, **overrides):
        client = ClientConfig(
            key="acme", name=overrides.get("client_name", "Acme Corp"), terms=30,
            address=overrides.get("client_address", ""),
            email=overrides.get("client_email", ""),
        )
        company = CompanyConfig(
            name=overrides.get("company_name", "My Co"),
            address=overrides.get("company_address", ""),
            payment_instructions=overrides.get("payment_instructions", ""),
        )
        items = [InvoiceLineItem(
            display_name=overrides.get("item_name", "Dev"),
            description=overrides.get("item_desc", ""),
            quantity=8, rate=150, discount=0, amount=1200,
        )]
        return Invoice(
            number="INV-000001", date=date(2026, 3, 1), due_date=date(2026, 3, 31),
            client=client, company=company, items=items, total=1200, currency="USD",
            group_name=overrides.get("group_name", ""),
        )

    def test_ampersand_in_company_name_is_escaped(self):
        html = generate_invoice_html(self._invoice(company_name="Smith & Jones"))
        assert "Smith &amp; Jones" in html
        assert "Smith & Jones" not in html

    def test_tags_do_not_reach_the_document(self):
        html = generate_invoice_html(self._invoice(
            client_name="<script>alert(1)</script>",
            item_desc="<b>bold</b>",
            payment_instructions="<style>*{display:none}</style>",
            group_name="<i>ref</i>",
        ))
        assert "<script>" not in html
        assert "&lt;script&gt;" in html
        assert "<b>bold</b>" not in html
        assert "<style>*{display:none}</style>" not in html
        assert "<i>ref</i>" not in html

    def test_quotes_in_a_logo_alt_attribute_are_escaped(self, tmp_path):
        logo = tmp_path / "logo.png"
        logo.write_bytes(b"\x89PNG\r\n\x1a\n")
        html = generate_invoice_html(self._invoice(company_name='Co" onerror="x'), logo)
        assert '<img class="company-logo"' in html
        assert 'onerror="x' not in html

    def test_ordinary_text_is_unchanged(self):
        html = generate_invoice_html(self._invoice(
            company_name="My Co", client_name="Acme Corp", item_name="Development",
        ))
        assert "My Co" in html
        assert "Acme Corp" in html
        assert "Development" in html


class TestLogoStaysInsideAccountingPath:
    """`accounting_path / logo` follows pathlib semantics, so an absolute logo
    replaces the left-hand side and the file is base64-embedded into the PDF."""

    def test_absolute_path_is_ignored(self, tmp_path):
        from istota.money.core.invoicing import _resolve_logo

        outside = tmp_path / "secret.png"
        outside.write_bytes(b"x")
        accounting = tmp_path / "accounting"
        accounting.mkdir()
        assert _resolve_logo(accounting, str(outside)) is None

    def test_parent_climb_is_ignored(self, tmp_path):
        from istota.money.core.invoicing import _resolve_logo

        outside = tmp_path / "secret.png"
        outside.write_bytes(b"x")
        accounting = tmp_path / "accounting"
        accounting.mkdir()
        assert _resolve_logo(accounting, "../secret.png") is None

    def test_relative_path_inside_resolves(self, tmp_path):
        from istota.money.core.invoicing import _resolve_logo

        accounting = tmp_path / "accounting"
        (accounting / "invoices").mkdir(parents=True)
        logo = accounting / "invoices" / "logo.png"
        logo.write_bytes(b"x")
        assert _resolve_logo(accounting, "invoices/logo.png") == logo.resolve()

    def test_missing_file_is_none(self, tmp_path):
        from istota.money.core.invoicing import _resolve_logo

        accounting = tmp_path / "accounting"
        accounting.mkdir()
        assert _resolve_logo(accounting, "invoices/nope.png") is None

    def test_blank_is_none(self, tmp_path):
        from istota.money.core.invoicing import _resolve_logo

        assert _resolve_logo(tmp_path, "") is None


class TestLogoIsReadThroughTheUsersTree:
    """ISSUE-775: the logo embedded in a PDF is read once, through a no-follow
    walk from the user root, so neither a linked ``money`` folder nor a leaf
    swapped for a link after the check reaches another user's file."""

    PNG = b"\x89PNG\r\n\x1a\n"
    SECRET = PNG + b"bob-logo-bytes"
    OWN = PNG + b"alice-logo-bytes"

    @pytest.fixture
    def tree(self, tmp_path, monkeypatch):
        import base64

        from istota.money.core import invoicing as invoicing_mod

        from tests.support import weasyprint_stub

        weasyprint_stub.install(monkeypatch)
        rendered: list[str] = []

        def capture(html, output_path, **kwargs):
            rendered.append(html)

        monkeypatch.setattr(invoicing_mod, "generate_invoice_pdf", capture)

        user_root = tmp_path / "Users" / "alice"
        data_dir = user_root / "Istota" / "money"
        (data_dir / "branding").mkdir(parents=True)
        bob_money = tmp_path / "Users" / "bob" / "Istota" / "money"
        (bob_money / "branding").mkdir(parents=True)
        (bob_money / "branding" / "logo.png").write_bytes(self.SECRET)
        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            'accounting_path = "."\ninvoice_output = "invoices"\nnext_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\nlogo = "branding/logo.png"\n\n'
            '[clients.acme]\nname = "Acme"\nterms = 30\n'
        )
        encoded = {
            name: base64.b64encode(value).decode() for name, value in
            (("secret", self.SECRET), ("own", self.OWN))
        }
        return types.SimpleNamespace(
            user_root=user_root, data_dir=data_dir, bob_money=bob_money,
            config_file=config_file, config=parse_invoicing_config(config_file),
            rendered=rendered, encoded=encoded,
        )

    def _create(self, t):
        from istota.money.core.invoicing import InvoiceRecordError, create_manual_invoice

        try:
            create_manual_invoice(
                config=t.config, data_dir=t.data_dir, accounting_path=t.data_dir,
                invoice_output_dir=t.data_dir / "invoices", client_key="acme",
                lines=[{"description": "x", "amount": 10}], config_path=t.config_file,
                user_root=t.user_root,
            )
        except InvoiceRecordError:
            pass
        assert len(t.rendered) == 1
        return t.rendered[0]

    def test_an_own_logo_is_embedded(self, tree):
        (tree.data_dir / "branding" / "logo.png").write_bytes(self.OWN)
        assert f"data:image/png;base64,{tree.encoded['own']}" in self._create(tree)

    SVG = (
        b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
        b'<image href="file:///etc/hostname" width="10" height="10"/></svg>'
    )

    def test_an_svg_logo_is_not_embedded(self, tree):
        """WeasyPrint falls back to SVG when Pillow cannot decode the bytes, and
        an SVG's ``<image href>`` is fetched like any other URL."""
        import base64

        (tree.data_dir / "branding" / "logo.png").write_bytes(self.SVG)
        html = self._create(tree)
        assert base64.b64encode(self.SVG).decode() not in html
        assert '<img class="company-logo"' not in html

    def test_the_media_type_comes_from_the_bytes(self, tree):
        jpeg = b"\xff\xd8\xff\xe0" + b"alice"
        (tree.data_dir / "branding" / "logo.png").write_bytes(jpeg)
        import base64

        assert f"data:image/jpeg;base64,{base64.b64encode(jpeg).decode()}" in self._create(tree)

    def test_a_linked_money_folder_is_not_followed(self, tree):
        import shutil

        shutil.rmtree(tree.data_dir)
        tree.data_dir.symlink_to(tree.bob_money, target_is_directory=True)
        assert tree.encoded["secret"] not in self._create(tree)

    def test_a_linked_logo_folder_is_not_followed(self, tree):
        import shutil

        shutil.rmtree(tree.data_dir / "branding")
        (tree.data_dir / "branding").symlink_to(
            tree.bob_money / "branding", target_is_directory=True,
        )
        assert tree.encoded["secret"] not in self._create(tree)

    def test_a_linked_logo_is_not_embedded(self, tree):
        own = tree.data_dir / "branding" / "real.png"
        own.write_bytes(self.OWN)
        (tree.data_dir / "branding" / "logo.png").symlink_to(own)
        assert tree.encoded["own"] not in self._create(tree)

    def test_a_logo_swapped_for_a_link_after_the_check_is_not_read(self, tree, monkeypatch):
        from istota.money.core import invoicing as invoicing_mod

        logo = tree.data_dir / "branding" / "logo.png"
        logo.write_bytes(self.OWN)
        real = invoicing_mod._resolve_logo

        def then_swap(*args, **kwargs):
            result = real(*args, **kwargs)
            logo.unlink()
            logo.symlink_to(tree.bob_money / "branding" / "logo.png")
            return result

        monkeypatch.setattr(invoicing_mod, "_resolve_logo", then_swap)
        assert tree.encoded["secret"] not in self._create(tree)


class TestPdfRendererFetchesOnlyDataUrls:
    """ISSUE-775: WeasyPrint's default fetcher opens any URL the document
    names, ``file:`` and ``http:`` included, from the host-side process. The
    one call site hands it a fetcher that answers ``data:`` and nothing else.
    WeasyPrint does not load on every development host, so this asserts at the
    seam: what the renderer is given."""

    @pytest.fixture
    def rendered(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoice_pdf
        from tests.support import weasyprint_stub

        calls = weasyprint_stub.install(monkeypatch)
        pdf = tmp_path / "invoices" / "2026" / "Invoice-000001-01_02_2026.pdf"
        generate_invoice_pdf("<p>x</p>", pdf, root=tmp_path)
        assert pdf.read_bytes() == b"%PDF"
        (html_kwargs,) = calls["html"]
        return {
            "html_kwargs": html_kwargs,
            "fetcher_kwargs": calls["fetchers"][0] if calls["fetchers"] else {},
            "delegated": calls["fetched"],
        }

    @pytest.mark.parametrize("url", [
        "file:///etc/hostname",
        "FILE:///etc/hostname",
        "http://192.0.2.1/x.png",
        "https://example.com/x.png",
        "ftp://example.com/x.png",
        "logo.png",
        "",
    ])
    def test_every_other_url_is_refused(self, rendered, url):
        fetcher = rendered["html_kwargs"].get("url_fetcher")
        assert fetcher is not None
        with pytest.raises(Exception):
            fetcher(url)
        assert rendered["delegated"] == []

    def test_a_data_url_is_fetched_by_a_data_only_urlfetcher(self, rendered):
        fetcher = rendered["html_kwargs"].get("url_fetcher")
        assert fetcher is not None
        assert fetcher("data:image/png;base64,AAAA") == "fetched"
        assert rendered["delegated"] == ["data:image/png;base64,AAAA"]
        assert set(rendered["fetcher_kwargs"]["allowed_protocols"]) == {"data"}


class TestLineAmountsAreCents:
    """ISSUE-1028: lines were summed unrounded and each printed rounded on its
    own, so the printed lines and the printed Amount Due disagreed."""

    def _entries(self):
        return [
            WorkEntry(date=date(2026, 11, d), client="acme", service="dev", qty=0.33)
            for d in (2, 3, 4)
        ]

    def _services(self):
        return {"dev": ServiceConfig(key="dev", display_name="Development", rate=62.5,
                                     income_account="Income:Dev")}

    def test_printed_lines_add_up_to_the_amount_due(self):
        client = ClientConfig(key="acme", name="Acme Corp", terms=30)
        invoice = generate_invoice(self._entries(), "Services", client,
                                   CompanyConfig(name="My Co"), self._services(),
                                   1, date(2026, 12, 1), currency="USD")
        assert [i.amount for i in invoice.items] == [20.63, 20.63, 20.63]
        assert f"{invoice.total:.2f}" == "61.89"
        html = generate_invoice_html(invoice)
        assert html.count("$20.63") == 3
        assert "$61.89" in html

    def test_income_lines_and_the_stored_total_agree_with_the_lines(self):
        from istota.money.core.invoicing import invoice_income_lines, invoice_total

        total = invoice_total(self._entries(), self._services())
        assert round(total, 2) == 61.89
        assert invoice_income_lines(self._entries(), self._services(), total) == {
            "Income:Dev": 61.89,
        }

    def test_a_manual_amount_is_cents_too(self):
        from istota.money.core.invoicing import invoice_total

        manual = WorkEntry(date=date(2026, 11, 2), client="acme", service="_manual",
                           amount=10.005)
        assert invoice_total([manual], {}) == 10.01

    def test_a_period_run_stores_the_printed_total(self, tmp_path):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(
            f'accounting_path = "{tmp_path}"\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "My Co"\n\n'
            '[clients.acme]\nname = "Acme Inc"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 62.5\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )
        for d in ("2026-11-02", "2026-11-03", "2026-11-04"):
            add_work_entry(tmp_path, d, "acme", "dev", qty=0.33)
        results = generate_invoices_for_period(
            config=parse_invoicing_config(config_file), config_path=config_file,
            accounting_path=tmp_path, data_dir=tmp_path, period="2026-11", dry_run=True,
        )
        assert [r["total"] for r in results] == [61.89]

    @pytest.mark.parametrize("qty,rate,expected", [(2.01, 62.5, 125.63), (0.35, 87.5, 30.63)])
    def test_float_noise_does_not_turn_a_half_cent_down(self, qty, rate, expected):
        # 2.01 * 62.5 is 125.62499999999999 in binary.
        from istota.money.core.invoicing import entry_line_item

        svc = ServiceConfig(key="dev", display_name="Dev", rate=rate)
        entry = WorkEntry(date=date(2026, 11, 2), client="acme", service="dev", qty=qty)
        assert entry_line_item(entry, svc).amount == expected

    def test_a_value_that_is_not_finite_passes_through(self):
        import math

        from istota.money.core.invoicing import line_cents

        assert line_cents(float("inf")) == float("inf")
        assert math.isnan(line_cents(float("nan")))

    def test_the_legacy_import_keeps_the_total_its_pdf_printed(self, tmp_path):
        from istota.money.work_migrate import plan_invoices

        config = InvoicingConfig(
            accounting_path="", invoice_output="invoices", next_invoice_number=1,
            company=CompanyConfig(name="My Co"), clients={}, services=self._services(),
        )
        entries = [
            WorkEntry(date=e.date, client="acme", service="dev", qty=0.33,
                      invoice="INV-000001", invoice_date=date(2026, 12, 1), uid=f"u{i}")
            for i, e in enumerate(self._entries())
        ]
        (record,) = plan_invoices(entries, config, tmp_path)
        assert record.total == 61.88
        assert sum(record.income_lines.values()) == pytest.approx(61.88)


# ---------------------------------------------------------------------------
# Spec money-currencies-and-eu-invoice-content, stage 7
# ---------------------------------------------------------------------------

_GOLDEN_DIR = Path(__file__).parent / "fixtures"


def _golden_invoices() -> dict:
    """Invoices of entities without a jurisdiction, rendered into the golden files.

    The files were captured from the renderer before stage 7 changed it, so the
    byte-for-byte check compares against what those invoices printed then.
    """
    from istota.money.core.invoicing import LogoImage

    usd = Invoice(
        number="INV-000042", date=date(2026, 3, 1), due_date=date(2026, 3, 31),
        client=ClientConfig(
            key="acme", name="Acme & Sons", terms=30,
            address="1 Example Way\nSpringfield", email="billing@example.com",
        ),
        company=CompanyConfig(
            name="Alice Consulting", address="2 Sample Street\nShelbyville",
            payment_instructions="Bank: Example Bank\nAccount: 000000",
        ),
        items=[
            InvoiceLineItem(display_name="Development", description="Sprint <3>",
                            quantity=8, rate=150, discount=25, amount=1175),
            InvoiceLineItem(display_name="Hosting", description="",
                            quantity=1, rate=40, discount=0, amount=40),
        ],
        total=1215, currency="USD", group_name="Retainer",
    )
    chf = Invoice(
        number="INV-000043", date=date(2026, 4, 2), due_date=None,
        client=ClientConfig(key="globex", name="Globex AG", terms="NET 15"),
        company=CompanyConfig(name="Alice Consulting"),
        items=[InvoiceLineItem(display_name="Workshop", description="Two days",
                               quantity=2, rate=600, discount=0, amount=1200)],
        total=1200, currency="CHF",
    )
    logo = LogoImage(b"\x89PNG\r\n\x1a\nfake", "image/png")
    return {"usd": (usd, None), "chf_logo": (chf, logo)}


class TestInvoicesWithoutAJurisdictionAreUnchanged:
    @pytest.mark.parametrize("name", ["usd", "chf_logo"])
    def test_the_html_is_byte_identical_to_the_golden_file(self, name):
        invoice, logo = _golden_invoices()[name]
        golden = (_GOLDEN_DIR / f"invoice_golden_{name}.html").read_bytes()
        assert generate_invoice_html(invoice, logo).encode("utf-8") == golden

    @pytest.mark.parametrize("currency, printed", [
        ("USD", "$1,200.00"), ("EUR", "€1,200.00"), ("GBP", "£1,200.00"),
        ("CHF", "CHF 1,200.00"),
    ])
    def test_format_money_is_unchanged(self, currency, printed):
        from istota.money.core.invoicing import format_money

        assert format_money(1200, currency) == printed


# Fabricated, checksum-valid NIP (weighted sum 82, mod 11 = 5).
_NIP = "5260000005"


def _pl_entity(**overrides) -> CompanyConfig:
    import dataclasses

    base = CompanyConfig(
        name="Jan Testowy Consulting", address="ul. Przykładowa 1\n00-001 Warszawa",
        key="jdg", currency="PLN", jurisdiction="PL", tax_id=_NIP,
        vat_status="exempt_subjective",
    )
    return dataclasses.replace(base, **overrides)


def _pl_client(**overrides) -> ClientConfig:
    import dataclasses

    base = ClientConfig(
        key="alpine", name="Alpine Research Foundation",
        address="Beispielweg 1\n8000 Zürich", country="CH", tax_id="CHE-100.200.300",
        currency="USD", invoice_language="pl-en", entity="jdg",
    )
    return dataclasses.replace(base, **overrides)


def _pl_config(entity=None, client=None) -> InvoicingConfig:
    entity = entity or _pl_entity()
    client = client or _pl_client()
    return InvoicingConfig(
        accounting_path="", invoice_output="invoices", next_invoice_number=1,
        company=entity, companies={"jdg": entity}, default_entity="jdg",
        clients={client.key: client},
        services={"consulting": ServiceConfig(
            key="consulting", display_name="Infrastructure consulting", rate=125,
            unit="h", pkwiu="62.02.30.0", ryczalt_rate="12",
        )},
    )


def _july_entries():
    """July work logged on the 3rd and the 28th: the sale is all of July."""
    return [
        WorkEntry(date=date(2027, 7, 3), client="alpine", service="consulting", qty=20,
                  description="Platform work", uid="u1"),
        WorkEntry(date=date(2027, 7, 28), client="alpine", service="consulting", qty=20,
                  uid="u2"),
    ]


@pytest.fixture
def fx_conn(tmp_path):
    from istota.money import db

    path = tmp_path / "money.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        yield conn


def _store_rates(conn, rates):
    from decimal import Decimal

    from istota.money.core import fx

    fx.store_rates(conn, [
        fx.FxRate("NBP", base, "PLN", day, Decimal(rate), ref)
        for base, day, rate, ref in rates
    ])


_JULY_RATES = [
    ("USD", date(2027, 7, 27), "4.1200", "143/A/NBP/2027"),
    ("USD", date(2027, 7, 29), "4.1300", "145/A/NBP/2027"),
    ("USD", date(2027, 7, 30), "4.1458", "146/A/NBP/2027"),
]


def _no_fetch(monkeypatch):
    from istota.money.core import fx

    monkeypatch.setattr(fx, "fetch_rates", lambda *a, **k: [])


class TestTaxSnapshot:
    def _build(self, conn, *, config=None, entries=None, issue=date(2027, 7, 31),
               period=None, **kwargs):
        from istota.money.core import vat
        from istota.money.core.invoicing import sale_for_entries

        config = config or _pl_config()
        entries = entries if entries is not None else _july_entries()
        client = next(iter(config.clients.values()))
        return vat.build_tax_snapshot(
            config, config.companies["jdg"], client, entries, issue,
            sale_for_entries(entries, issue, period=period),
            currency=client.currency or "PLN", conn=conn, **kwargs,
        )

    def test_the_happy_path_snapshot_equals_the_fixture(self, fx_conn):
        import json

        _store_rates(fx_conn, _JULY_RATES)
        expected = json.loads((_GOLDEN_DIR / "tax_snapshot_happy_path.json").read_text())
        assert self._build(fx_conn) == expected

    def test_july_work_issued_on_the_31st_is_all_of_july_at_the_30th_rate(self, fx_conn):
        _store_rates(fx_conn, _JULY_RATES)

        snapshot = self._build(fx_conn)

        assert snapshot["sale"] == {"date": None, "period": ["2027-07-01", "2027-07-31"]}
        assert snapshot["fx"]["basis_date"] == "2027-07-31"
        assert snapshot["fx"]["rate_date"] == "2027-07-30"

    def test_the_fx_basis_is_the_period_end_when_it_is_before_the_issue(self, fx_conn):
        _store_rates(fx_conn, _JULY_RATES + [("USD", date(2027, 8, 2), "4.2000", "148/A/NBP/2027")])

        snapshot = self._build(fx_conn, issue=date(2027, 8, 3))

        assert snapshot["sale"] == {"date": None, "period": ["2027-07-01", "2027-07-31"]}
        assert snapshot["fx"]["basis_date"] == "2027-07-31"
        assert snapshot["fx"]["rate_date"] == "2027-07-30"
        assert snapshot["fx"]["ref"] == "146/A/NBP/2027"

    def test_an_issue_mid_month_caps_the_period_end(self, fx_conn):
        _store_rates(fx_conn, [("USD", date(2027, 7, 14), "4.1100", "136/A/NBP/2027")])
        entries = _july_entries()
        entries[1].date = date(2027, 7, 10)

        snapshot = self._build(fx_conn, entries=entries, issue=date(2027, 7, 15))

        assert snapshot["sale"] == {"date": None, "period": ["2027-07-01", "2027-07-15"]}
        assert snapshot["fx"]["basis_date"] == "2027-07-15"
        assert snapshot["fx"]["rate_date"] == "2027-07-14"

    def test_work_across_months_spans_both_calendar_months(self, fx_conn):
        _store_rates(fx_conn, _JULY_RATES)
        entries = _july_entries()
        entries[0].date = date(2027, 6, 20)

        snapshot = self._build(fx_conn, entries=entries)

        assert snapshot["sale"] == {"date": None, "period": ["2027-06-01", "2027-07-31"]}

    def test_the_generated_period_month_is_the_sale_period(self, fx_conn):
        _store_rates(fx_conn, _JULY_RATES + [("USD", date(2027, 8, 2), "4.2000", "148/A/NBP/2027")])
        entries = _july_entries()
        entries[0].date = date(2027, 6, 28)

        snapshot = self._build(fx_conn, entries=entries, issue=date(2027, 8, 3), period="2027-07")

        assert snapshot["sale"] == {"date": None, "period": ["2027-06-01", "2027-07-31"]}
        assert snapshot["fx"]["rate_date"] == "2027-07-30"

    def test_unbilled_work_before_the_period_month_reaches_back_to_its_month(self, fx_conn):
        """Generation bills every unbilled entry up to the period's end, earlier months too."""
        _store_rates(fx_conn, _JULY_RATES)
        entries = _july_entries()
        entries[0].date = date(2027, 6, 10)
        entries[1].date = date(2027, 6, 20)

        snapshot = self._build(fx_conn, entries=entries, issue=date(2027, 7, 31), period="2027-07")

        assert snapshot["sale"] == {"date": None, "period": ["2027-06-01", "2027-07-31"]}
        assert snapshot["fx"]["rate_date"] == "2027-07-30"

    def test_work_on_one_day_is_a_sale_date(self, fx_conn):
        _store_rates(fx_conn, _JULY_RATES)
        entries = _july_entries()[:1]
        entries[0].date = date(2027, 7, 30)

        snapshot = self._build(fx_conn, entries=entries)

        assert snapshot["sale"] == {"date": "2027-07-30", "period": None}
        assert snapshot["fx"]["rate_date"] == "2027-07-29"

    def test_an_invoice_in_pln_has_no_fx_block(self, fx_conn):
        config = _pl_config(client=_pl_client(currency="PLN"))
        snapshot = self._build(fx_conn, config=config)
        assert snapshot["currency"] == "PLN"
        assert snapshot["fx"] is None

    @pytest.mark.parametrize("jurisdiction", ["", "US"])
    def test_an_entity_outside_poland_has_no_snapshot(self, fx_conn, jurisdiction):
        config = _pl_config(entity=_pl_entity(jurisdiction=jurisdiction))
        assert self._build(fx_conn, config=config) == {}

    def test_a_polish_buyer_of_an_exempt_seller_gets_zw_and_the_exemption(self, fx_conn):
        config = _pl_config(client=_pl_client(country="PL", tax_id="1234563218", currency="PLN"))
        snapshot = self._build(fx_conn, config=config)
        assert {line["rate_code"] for line in snapshot["lines"]} == {"zw"}
        assert snapshot["annotations"] == {
            "reverse_charge": False, "exemption": "art. 113 ust. 1 ustawy o VAT",
            "np_basis": None,
        }

    def test_a_manual_line_carries_what_was_entered_on_it(self, fx_conn):
        _store_rates(fx_conn, _JULY_RATES)
        manual = WorkEntry(date=date(2027, 7, 30), client="alpine", service="_manual",
                           amount=300, description="Travel", uid="m1")

        snapshot = self._build(fx_conn, entries=[manual], line_overrides={
            "m1": {"unit": "km", "pkwiu": "49.32", "ryczalt_rate": "8.5"},
        })

        (line,) = snapshot["lines"]
        assert (line["description"], line["unit"], line["pkwiu"], line["ryczalt_rate"]) == (
            "Travel", "km", "49.32", "8.5",
        )
        assert (line["net"], line["service"], line["rate_code"]) == ("300.00", "", "np_I")

    def test_a_bare_manual_line_has_no_pkwiu_or_ryczalt_rate(self, fx_conn):
        _store_rates(fx_conn, _JULY_RATES)
        manual = WorkEntry(date=date(2027, 7, 30), client="alpine", service="_manual",
                           amount=300, description="Travel", uid="m1")
        (line,) = self._build(fx_conn, entries=[manual])["lines"]
        assert (line["unit"], line["pkwiu"], line["ryczalt_rate"]) == ("szt.", "", "")


class TestIssueTimeRefusals:
    def _refusal(self, conn, **kwargs):
        from istota.money.core import vat

        with pytest.raises(vat.InvoiceTaxError) as caught:
            TestTaxSnapshot()._build(conn, **kwargs)
        return caught.value

    def test_an_entity_with_no_nip(self, fx_conn):
        error = self._refusal(fx_conn, config=_pl_config(entity=_pl_entity(tax_id="")))
        assert error.code == "seller_tax_id_missing"

    def test_a_polish_business_with_no_nip(self, fx_conn):
        config = _pl_config(client=_pl_client(country="PL", tax_id="", currency="PLN"))
        assert self._refusal(fx_conn, config=config).code == "buyer_tax_id_missing"

    def test_an_eu_business_with_no_vat_numbers(self, fx_conn):
        config = _pl_config(client=_pl_client(country="DE", tax_id=""))
        assert self._refusal(fx_conn, config=config).code == "seller_vat_id_missing"

    def test_a_consumer_abroad_with_no_treatment(self, fx_conn):
        config = _pl_config(client=_pl_client(is_business=False))
        assert self._refusal(fx_conn, config=config).code == "consumer_abroad"

    def test_work_dated_after_the_issue_is_an_advance_invoice(self, fx_conn):
        _store_rates(fx_conn, _JULY_RATES)
        entries = _july_entries()
        entries[1].date = date(2027, 8, 2)
        error = self._refusal(fx_conn, entries=entries)
        assert error.code == "advance_invoice"
        assert "Advance invoices are not supported yet" in error.message

    def test_no_rate_refuses_with_the_rate_message(self, fx_conn, monkeypatch):
        _no_fetch(monkeypatch)
        error = self._refusal(fx_conn)
        assert error.code == "fx_rate_unavailable"
        assert "NBP table A has no USD rate" in error.message

class TestChargedVatSnapshot:
    """ISSUE-1341: a registered seller's invoice charges VAT instead of being refused."""

    def test_a_domestic_sale_in_pln_charges_23_percent(self, fx_conn):
        config = _pl_config(
            entity=_pl_entity(vat_status="registered"),
            client=_pl_client(country="PL", tax_id="1234563218", currency="PLN"),
        )

        snapshot = TestTaxSnapshot()._build(fx_conn, config=config)

        assert snapshot["totals"] == [
            {"rate_code": "23", "net": "5000.00", "vat": "1150.00", "vat_pln": None},
        ]
        assert (snapshot["net_total"], snapshot["vat_total"], snapshot["gross_total"]) == (
            "5000.00", "1150.00", "6150.00",
        )
        assert snapshot["fx"] is None

    def test_a_sale_in_usd_states_the_vat_in_pln_at_the_nbp_rate(self, fx_conn):
        _store_rates(fx_conn, _JULY_RATES)
        config = _pl_config(
            entity=_pl_entity(vat_status="registered"),
            client=_pl_client(country="PL", tax_id="1234563218", currency="USD"),
        )

        snapshot = TestTaxSnapshot()._build(fx_conn, config=config)

        assert snapshot["totals"] == [
            {"rate_code": "23", "net": "5000.00", "vat": "1150.00", "vat_pln": "4767.67"},
        ]
        assert snapshot["gross_total"] == "6150.00"
        assert snapshot["fx"]["rate"] == "4.1458"

    @pytest.mark.parametrize("status", ["exempt_subjective", ""])
    def test_a_seller_not_registered_is_refused_vat_a_client_override_asks_for(
        self, fx_conn, status,
    ):
        config = _pl_config(
            entity=_pl_entity(vat_status=status),
            client=_pl_client(country="PL", tax_id="1234563218", currency="PLN",
                              vat_treatment="23"),
        )
        error = TestIssueTimeRefusals()._refusal(fx_conn, config=config)
        assert error.code == "vat_charged_not_registered"


def _snapshot_invoice(**tax_overrides) -> Invoice:
    import json

    tax = json.loads((_GOLDEN_DIR / "tax_snapshot_happy_path.json").read_text())
    tax.update(tax_overrides)
    config = _pl_config()
    return Invoice(
        number="INV-000007", date=date(2027, 7, 31), due_date=date(2027, 8, 30),
        client=config.clients["alpine"], company=config.companies["jdg"],
        items=[], total=5000, currency="USD", tax=tax,
    )


class TestPolishInvoiceHtml:
    def test_it_prints_both_tax_ids_the_annotations_and_the_nbp_rate(self):
        html = generate_invoice_html(_snapshot_invoice())
        assert "5260000005" in html
        assert "CHE-100.200.300" in html
        assert "Odwrotne obciążenie / Reverse charge" in html
        assert (
            "Usługa niepodlegająca opodatkowaniu w Polsce (art. 28b ustawy o VAT) / "
            "Not subject to Polish VAT, place of supply outside Poland (Art. 28b)"
        ) in html
        assert (
            'Kurs NBP <span class="nowrap">146/A/NBP/2027</span> z 30.07.2027: 1 USD = 4,1458 PLN'
        ) in html
        assert "VAT w PLN" not in html

    def test_pl_en_labels(self):
        html = generate_invoice_html(_snapshot_invoice())
        assert "Faktura / Invoice" in html
        assert (
            '<span class="phrase">Data wystawienia /</span><br><span class="phrase">Date of issue</span>'
        ) in html
        assert "01.07.2027 - 31.07.2027" in html
        assert "PKWiU" in html and "62.02.30.0" in html
        assert ">np<" in html

    def test_amounts_are_formatted_for_the_language(self):
        html = generate_invoice_html(_snapshot_invoice())
        assert "5\xa0000,00\xa0USD" in html
        english = generate_invoice_html(_snapshot_invoice(language="en"))
        assert "$5,000.00" in english
        assert "Faktura" not in english

    def test_the_bank_account_is_printed(self):
        tax_seller = dict(_snapshot_invoice().tax["seller"])
        tax_seller.update(bank_iban="PL00123456780000000000000000", bank_swift="ABCDPLPW")  # private-data-ok
        html = generate_invoice_html(_snapshot_invoice(seller=tax_seller))
        assert "PL00123456780000000000000000" in html  # private-data-ok
        assert "ABCDPLPW" in html

    def test_an_exempt_domestic_invoice_prints_the_basis_and_no_rate(self):
        html = generate_invoice_html(_snapshot_invoice(
            currency="PLN", fx=None,
            annotations={"reverse_charge": False, "exemption": "art. 113 ust. 1 ustawy o VAT",
                         "np_basis": None},
        ))
        assert "art. 113 ust. 1 ustawy o VAT" in html
        assert "Kurs NBP" not in html
        assert "Odwrotne obciążenie" not in html

    def test_charged_vat_prints_the_vat_in_pln(self):
        html = generate_invoice_html(_snapshot_invoice(
            totals=[{"rate_code": "23", "net": "5000.00", "vat": "1150.00", "vat_pln": "4767.67"}],
            vat_total="1150.00", gross_total="6150.00",
        ))
        assert "VAT w PLN / VAT in PLN: 4\xa0767,67\xa0zł" in html

    def test_text_in_the_snapshot_is_escaped(self):
        buyer = dict(_snapshot_invoice().tax["buyer"], name="<b>Acme & Co</b>")
        html = generate_invoice_html(_snapshot_invoice(buyer=buyer))
        assert "<b>Acme" not in html
        assert "&lt;b&gt;Acme &amp; Co&lt;/b&gt;" in html


class TestPolishInvoiceLayout:
    """The page furniture of a snapshot invoice: footer, page breaks, header grid, wrapping."""

    def test_every_page_carries_the_number_the_seller_and_the_page_count(self):
        seller = dict(_snapshot_invoice().tax["seller"], name="Józef Żółć-Ślęzak")
        html = generate_invoice_html(_snapshot_invoice(seller=seller))
        page_rule = html[html.index("@page"):html.index("body {")]
        assert '@bottom-left { content: "Faktura / Invoice INV-000007 \\0000b7  J\\0000f3 zef' in page_rule
        assert "\\00017b \\0000f3 \\000142 \\000107 -\\00015a l\\000119 zak" in page_rule
        assert (
            '@bottom-right { content: "Strona " counter(page) "/" counter(pages) '
            '" / Page " counter(page) " of " counter(pages);'
        ) in page_rule

    def test_the_page_label_follows_the_invoice_language(self):
        english = generate_invoice_html(_snapshot_invoice(language="en"))
        polish = generate_invoice_html(_snapshot_invoice(language="pl"))
        assert 'content: "Page " counter(page) " of " counter(pages);' in english
        assert 'content: "Strona " counter(page) "/" counter(pages);' in polish

    def test_a_name_cannot_close_the_style_element(self):
        seller = dict(_snapshot_invoice().tax["seller"], name='Evil"; } </style><b>x')
        html = generate_invoice_html(_snapshot_invoice(seller=seller))
        style = html[html.index("<style>"):html.index("</style>")]
        assert "Evil\\000022 ; \\00007d  \\00003c /style\\00003e \\00003c b\\00003e x" in style
        assert html.count("</style>") == 1

    def test_the_closing_block_is_kept_together(self):
        html = generate_invoice_html(_snapshot_invoice())
        assert ".closing { break-inside: avoid; }" in html
        closing = html[html.index('<div class="closing">'):html.index("</body>")]
        assert "Odwrotne obciążenie" in closing
        assert "Kurs NBP" in closing
        assert ".items tr { break-inside: avoid; }" in html

    def test_the_nbp_table_number_does_not_break(self):
        html = generate_invoice_html(_snapshot_invoice())
        assert ".nowrap { white-space: nowrap; }" in html
        assert html.count('<span class="nowrap">146/A/NBP/2027</span>') == 2

    def test_the_header_is_a_label_value_grid(self):
        html = generate_invoice_html(_snapshot_invoice(language="pl-en"))
        grid = html[html.index('<table class="meta-grid">'):html.index("</table>")]
        assert (
            '<tr><td class="meta-label"><span class="phrase">Data wystawienia /</span><br>'
            '<span class="phrase">Date of issue</span></td>'
            '<td class="meta-value">31.07.2027</td></tr>'
        ) in grid
        assert '<td class="meta-value">01.07.2027 - 31.07.2027</td>' in grid
        assert grid.count('<td class="meta-label">') == 4
        assert "table.meta-grid td.meta-value { padding-left: 12px; white-space: nowrap; }" in html

    def test_headers_break_only_between_the_polish_and_the_english(self):
        html = generate_invoice_html(_snapshot_invoice())
        assert (
            '<th class="right"><span class="phrase">Cena jedn. netto /</span><br>'
            '<span class="phrase">Unit net price</span></th>'
        ) in html
        assert '<td class="desc">' in html
        english = generate_invoice_html(_snapshot_invoice(language="en"))
        assert '<th class="right"><span class="phrase">Unit net price</span></th>' in english


_PL_TOML = (
    'invoice_output = "invoices"\n'
    'next_invoice_number = 1\n'
    'default_entity = "jdg"\n\n'
    '[companies.jdg]\nname = "Jan Testowy Consulting"\ncurrency = "PLN"\n'
    f'jurisdiction = "PL"\ntax_id = "{_NIP}"\nvat_status = "exempt_subjective"\n\n'
    '[clients.alpine]\nname = "Alpine Research Foundation"\nterms = 30\n'
    'country = "CH"\ntax_id = "CHE-100.200.300"\ncurrency = "USD"\n'
    'invoice_language = "pl-en"\n\n'
    '[clients.beta]\nname = "Beta GmbH"\nterms = 30\ncountry = "DE"\n'
    'currency = "EUR"\n\n'
    '[services.consulting]\ndisplay_name = "Infrastructure consulting"\nrate = 125\n'
    'type = "hours"\nunit = "h"\npkwiu = "62.02.30.0"\nryczalt_rate = "12"\n'
)


class TestPolishGeneration:
    """Generation and manual creation store the snapshot and render from it."""

    def _setup(self, tmp_path, monkeypatch, toml=_PL_TOML):
        from datetime import timedelta

        from istota.money import db
        from istota.money.core import invoicing as invoicing_mod
        from istota.money.work import ensure_store

        config_file = tmp_path / "invoicing.toml"
        config_file.write_text(f'accounting_path = "{tmp_path}"\n' + toml)
        rendered: list[str] = []

        def fake_pdf(html, output_path, **kwargs):
            rendered.append(html)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"%PDF-1.4")

        monkeypatch.setattr(invoicing_mod, "generate_invoice_pdf", fake_pdf)
        _no_fetch(monkeypatch)
        today = date.today()
        with db.get_db(ensure_store(tmp_path)) as conn:
            _store_rates(conn, [
                ("USD", today - timedelta(days=n), "4.0000", f"{n}/A/NBP/X") for n in range(1, 12)
            ])
        return config_file, parse_invoicing_config(config_file), rendered

    def _add(self, tmp_path, client, days_ago, qty=8, **fields):
        from datetime import timedelta

        from istota.money.work import add_work_entry

        day = (date.today() - timedelta(days=days_ago)).isoformat()
        add_work_entry(tmp_path, day, client, "consulting", qty=qty, **fields)

    def test_a_generated_invoice_stores_and_prints_its_snapshot(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import get_invoice

        config_file, config, rendered = self._setup(tmp_path, monkeypatch)
        self._add(tmp_path, "alpine", 3)
        self._add(tmp_path, "alpine", 2)

        generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, client_filter="alpine",
        )

        record = get_invoice(tmp_path, "INV-000001")
        assert record.tax["jurisdiction"] == "PL"
        assert record.tax["gross_total"] == f"{record.total:.2f}" == "2000.00"
        assert record.tax["fx"]["rate"] == "4.0000"
        assert record.currency == record.tax["currency"] == "USD"
        assert "Faktura / Invoice" in rendered[0]
        assert _NIP in rendered[0]

    def test_the_period_month_of_a_run_is_the_sale_period(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import get_invoice

        from istota.money import db
        from istota.money.core import invoicing as invoicing_mod
        from istota.money.work import add_work_entry, ensure_store

        class IssueDay(date):
            @classmethod
            def today(cls):
                return cls(2027, 7, 20)

        config_file, config, _rendered = self._setup(tmp_path, monkeypatch)
        monkeypatch.setattr(invoicing_mod, "date", IssueDay)
        with db.get_db(ensure_store(tmp_path)) as conn:
            _store_rates(conn, [("USD", date(2027, 7, 19), "4.0000", "137/A/NBP/2027")])
        add_work_entry(tmp_path, "2027-07-05", "alpine", "consulting", qty=8)
        add_work_entry(tmp_path, "2027-07-06", "alpine", "consulting", qty=8)

        generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, client_filter="alpine", period="2027-07",
        )

        sale = get_invoice(tmp_path, "INV-000001").tax["sale"]
        assert sale == {"date": None, "period": ["2027-07-01", "2027-07-20"]}

    def test_a_client_refused_under_two_entities_names_each(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import InvoicesRefused, generate_invoices_for_period

        second = (
            '[companies.studio]\nname = "Studio"\ncurrency = "PLN"\njurisdiction = "PL"\n'
            f'tax_id = "{_NIP}"\nvat_status = "exempt_subjective"\n\n[clients.alpine]'
        )
        config_file, config, _rendered = self._setup(
            tmp_path, monkeypatch, _PL_TOML.replace("[clients.alpine]", second),
        )
        self._add(tmp_path, "beta", 3)
        self._add(tmp_path, "beta", 3, entity="studio")

        with pytest.raises(InvoicesRefused) as caught:
            generate_invoices_for_period(
                config=config, config_path=config_file, accounting_path=tmp_path,
                data_dir=tmp_path,
            )

        assert [(r["client_key"], r["entity"]) for r in caught.value.refused] == [
            ("beta", "jdg"), ("beta", "studio"),
        ]
        assert "Beta GmbH (jdg): " in str(caught.value)
        assert "Beta GmbH (studio): " in str(caught.value)

    def test_a_refused_client_is_skipped_and_the_others_issue(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import InvoicesRefused, generate_invoices_for_period
        from istota.money.work import get_invoice, list_invoices

        config_file, config, _rendered = self._setup(tmp_path, monkeypatch)
        self._add(tmp_path, "alpine", 3)
        self._add(tmp_path, "beta", 3)

        with pytest.raises(InvoicesRefused) as caught:
            generate_invoices_for_period(
                config=config, config_path=config_file, accounting_path=tmp_path,
                data_dir=tmp_path,
            )

        error = caught.value
        assert error.code == "seller_vat_id_missing"
        assert [r["client_key"] for r in error.refused] == ["beta"]
        assert [r["invoice_number"] for r in error.issued] == ["INV-000001"]
        assert [r.client for r in list_invoices(tmp_path)] == ["alpine"]
        assert get_invoice(tmp_path, "INV-000001").tax["buyer"]["country"] == "CH"
        assert parse_invoicing_config(config_file).next_invoice_number == 2

    def test_the_dry_run_reports_the_refusal_issue_would_raise(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import InvoicesRefused, generate_invoices_for_period
        from istota.money.work import list_invoices

        config_file, config, rendered = self._setup(tmp_path, monkeypatch)
        self._add(tmp_path, "alpine", 3)
        self._add(tmp_path, "beta", 3)

        with pytest.raises(InvoicesRefused) as previewed:
            generate_invoices_for_period(
                config=config, config_path=config_file, accounting_path=tmp_path,
                data_dir=tmp_path, dry_run=True,
            )
        with pytest.raises(InvoicesRefused) as issued:
            generate_invoices_for_period(
                config=config, config_path=config_file, accounting_path=tmp_path,
                data_dir=tmp_path, client_filter="beta",
            )

        assert previewed.value.refused == issued.value.refused
        assert [(r["client_key"], r["error"]) for r in previewed.value.refused] == [
            ("beta", "seller_vat_id_missing"),
        ]
        assert [r["client_key"] for r in previewed.value.issued] == ["alpine"]
        assert rendered == []
        assert list_invoices(tmp_path) == []

    def _no_stored_rate(self, tmp_path, monkeypatch, fetch=lambda *a, **k: []):
        from istota.money import db
        from istota.money.core import fx
        from istota.money.work import ensure_store

        fetched: list = []
        config_file, config, rendered = self._setup(tmp_path, monkeypatch)
        with db.get_db(ensure_store(tmp_path)) as conn:
            conn.execute("DELETE FROM money_fx_rates")
        monkeypatch.setattr(
            fx, "fetch_rates", lambda *a, **k: fetched.append(a) or fetch(*a, **k),
        )
        self._add(tmp_path, "alpine", 3)
        kwargs = dict(config=config, config_path=config_file, accounting_path=tmp_path,
                      data_dir=tmp_path)
        return kwargs, fetched, rendered

    def test_the_dry_run_counts_an_invoice_whose_rate_issuing_fetches(self, tmp_path, monkeypatch):
        """ISSUE-1397: the first foreign invoice was refused in the preview, so it
        could not be issued from the page, and issuing is what fetches the rate."""
        from decimal import Decimal

        from istota.money.core import fx
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import get_invoice

        def rates(source, currencies, start, end, **_):
            return [fx.FxRate(source, c, "PLN", end, Decimal("3.6"), "1/A/NBP/2027")
                    for c in currencies]

        kwargs, fetched, _rendered = self._no_stored_rate(tmp_path, monkeypatch, rates)
        [preview] = generate_invoices_for_period(**kwargs, dry_run=True)
        assert preview["rate_pending"] is True
        assert fetched == []

        [issued] = generate_invoices_for_period(**kwargs)
        assert len(fetched) == 1
        assert "rate_pending" not in issued
        assert issued["total"] == preview["total"]
        assert issued["invoice_number"] == preview["invoice_number"]
        tax = get_invoice(tmp_path, issued["invoice_number"]).tax
        assert "rate_pending" not in tax
        assert tax["fx"]["rate"] == "3.6"

        # The rate is stored now, so the next preview promises nothing.
        self._add(tmp_path, "alpine", 3)
        [again] = generate_invoices_for_period(**kwargs, dry_run=True)
        assert "rate_pending" not in again

    def test_a_failed_fetch_issues_nothing_and_takes_no_number(self, tmp_path, monkeypatch):
        from istota.money.core.fx import FxFetchError
        from istota.money.core.invoicing import InvoicesRefused, generate_invoices_for_period
        from istota.money.work import get_uninvoiced_entries, list_invoices

        def fail(*_a, **_k):
            raise FxFetchError("HTTP 503")

        kwargs, _fetched, rendered = self._no_stored_rate(tmp_path, monkeypatch, fail)
        with pytest.raises(InvoicesRefused) as caught:
            generate_invoices_for_period(**kwargs)

        [refusal] = caught.value.refused
        assert refusal["error"] == "fx_rate_unavailable"
        assert "could not be fetched: HTTP 503" in refusal["detail"]
        assert "table B" not in refusal["detail"]
        assert (list_invoices(tmp_path), rendered) == ([], [])
        assert len(get_uninvoiced_entries(tmp_path)) == 1
        assert parse_invoicing_config(kwargs["config_path"]).next_invoice_number == 1

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_without_nbp_among_the_sources_nothing_is_requested(
        self, tmp_path, monkeypatch, dry_run,
    ):
        from istota.money.core.invoicing import InvoicesRefused, generate_invoices_for_period

        kwargs, fetched, _rendered = self._no_stored_rate(tmp_path, monkeypatch)
        with pytest.raises(InvoicesRefused) as caught:
            generate_invoices_for_period(**kwargs, dry_run=dry_run, nbp=False)

        assert fetched == []
        [refusal] = caught.value.refused
        assert refusal["error"] == "fx_rate_unavailable"
        assert "fx_sources" in refusal["detail"]
        assert "fx sync --backfill-days" in refusal["detail"]

    def test_a_stored_rate_issues_without_nbp_among_the_sources(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period

        config_file, config, _rendered = self._setup(tmp_path, monkeypatch)
        self._add(tmp_path, "alpine", 3)
        assert len(generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, nbp=False,
        )) == 1

    def test_a_manual_invoice_without_nbp_among_the_sources_is_refused(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import create_manual_invoice
        from istota.money.core.vat import InvoiceTaxError
        from istota.money.work import list_invoices

        kwargs, fetched, rendered = self._no_stored_rate(tmp_path, monkeypatch)
        with pytest.raises(InvoiceTaxError, match="fx_sources"):
            create_manual_invoice(
                **kwargs, invoice_output_dir=tmp_path / "invoices", client_key="alpine",
                lines=[{"description": "Licence", "amount": 300.0}], nbp=False,
            )
        assert (fetched, rendered, list_invoices(tmp_path)) == ([], [], [])

    def test_an_entity_without_a_jurisdiction_stores_no_snapshot(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry, get_invoice

        config_file, config = TestTransactionalGeneration()._setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=8)
        generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path,
        )
        record = get_invoice(tmp_path, "INV-000001")
        assert record.tax == {}
        assert record.tax_json == "{}"

    def test_a_manual_invoice_stores_the_line_fields(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import create_manual_invoice
        from istota.money.work import get_invoice

        config_file, config, rendered = self._setup(tmp_path, monkeypatch)
        create_manual_invoice(
            config=config, data_dir=tmp_path, accounting_path=tmp_path,
            invoice_output_dir=tmp_path / "invoices", client_key="alpine",
            lines=[
                {"service": "consulting", "qty": 2, "description": "Review"},
                {"description": "Licence", "amount": 300, "unit": "szt.",
                 "pkwiu": "58.29", "ryczalt_rate": "8.5"},
            ],
            config_path=config_file,
        )
        lines = get_invoice(tmp_path, "INV-000001").tax["lines"]
        assert [(line["description"], line["pkwiu"], line["ryczalt_rate"]) for line in lines] == [
            ("Infrastructure consulting", "62.02.30.0", "12"),
            ("Licence", "58.29", "8.5"),
        ]
        assert "58.29" in rendered[0]

    def test_a_refused_manual_invoice_writes_nothing(self, tmp_path, monkeypatch):
        from istota.money.core import vat
        from istota.money.core.invoicing import create_manual_invoice
        from istota.money.work import list_invoices, load_work_entries

        config_file, config, rendered = self._setup(tmp_path, monkeypatch)
        with pytest.raises(vat.InvoiceTaxError) as caught:
            create_manual_invoice(
                config=config, data_dir=tmp_path, accounting_path=tmp_path,
                invoice_output_dir=tmp_path / "invoices", client_key="beta",
                lines=[{"description": "Licence", "amount": 300}], config_path=config_file,
            )
        assert caught.value.code == "seller_vat_id_missing"
        assert rendered == []
        assert list_invoices(tmp_path) == []
        assert load_work_entries(tmp_path) == []

    @pytest.mark.parametrize("extra, message", [
        ({"pkwiu": "62-02"}, "PKWiU"),
        ({"ryczalt_rate": "11"}, "ryczałt"),
        ({"unit": "x" * 17}, "unit"),
        ({"unit": 3}, "unit"),
    ])
    def test_a_bad_manual_line_field_is_refused(self, tmp_path, monkeypatch, extra, message):
        from istota.money.core.invoicing import create_manual_invoice

        config_file, config, _rendered = self._setup(tmp_path, monkeypatch)
        with pytest.raises(ValueError, match=message):
            create_manual_invoice(
                config=config, data_dir=tmp_path, accounting_path=tmp_path,
                invoice_output_dir=tmp_path / "invoices", client_key="alpine",
                lines=[{"description": "Licence", "amount": 300, **extra}],
                config_path=config_file,
            )

    def test_a_service_line_takes_its_fields_from_the_service(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import create_manual_invoice

        config_file, config, _rendered = self._setup(tmp_path, monkeypatch)
        with pytest.raises(ValueError, match="from the service"):
            create_manual_invoice(
                config=config, data_dir=tmp_path, accounting_path=tmp_path,
                invoice_output_dir=tmp_path / "invoices", client_key="alpine",
                lines=[{"service": "consulting", "qty": 1, "pkwiu": "62.01"}],
                config_path=config_file,
            )

    def test_work_cannot_be_added_by_hand_to_an_invoice_with_a_snapshot(
        self, tmp_path, monkeypatch,
    ):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import assign_invoice_number_by_uids, load_work_entries

        config_file, config, _rendered = self._setup(tmp_path, monkeypatch)
        self._add(tmp_path, "alpine", 3)
        generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, client_filter="alpine",
        )
        self._add(tmp_path, "alpine", 1, qty=2)
        (later,) = [e for e in load_work_entries(tmp_path) if not e.invoice]
        with pytest.raises(ValueError, match="tax content"):
            assign_invoice_number_by_uids(tmp_path, [later.uid], "INV-000001")


def _vat_toml(vat_account=""):
    """A VAT-registered entity with a Polish client billed in PLN."""
    entity_line = f'vat_account = "{vat_account}"\n' if vat_account else ""
    return (
        _PL_TOML.replace('vat_status = "exempt_subjective"\n',
                         f'vat_status = "registered"\n{entity_line}')
        + '\n[clients.gamma]\nname = "Gamma Sp. z o.o."\nterms = 14\ncountry = "PL"\n'
        'tax_id = "1234563218"\ncurrency = "PLN"\ninvoice_language = "pl"\n'
    )


class TestChargedVatIssue:
    """ISSUE-1341: the stored total is gross, and income_lines carry the VAT apart."""

    def test_a_generated_invoice_stores_the_gross_total_and_books_the_vat_apart(
        self, tmp_path, monkeypatch,
    ):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import get_invoice

        polish = TestPolishGeneration()
        config_file, config, _rendered = polish._setup(tmp_path, monkeypatch, _vat_toml())
        polish._add(tmp_path, "gamma", 3)
        polish._add(tmp_path, "gamma", 2)

        (summary,) = generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, client_filter="gamma",
        )

        record = get_invoice(tmp_path, "INV-000001")
        assert record.tax["vat_total"] == "460.00"
        assert record.tax["gross_total"] == f"{record.total:.2f}" == "2460.00"
        assert summary["total"] == 2460.0
        assert record.income_lines == {
            "Income:Consulting": 2000.0, "Liabilities:VAT:Payable": 460.0,
        }

    def test_the_entity_names_the_vat_account(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import get_invoice

        polish = TestPolishGeneration()
        config_file, config, _rendered = polish._setup(
            tmp_path, monkeypatch, _vat_toml("Liabilities:Taxes:VAT"),
        )
        polish._add(tmp_path, "gamma", 3)
        generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, client_filter="gamma",
        )
        assert get_invoice(tmp_path, "INV-000001").income_lines == {
            "Income:Consulting": 1000.0, "Liabilities:Taxes:VAT": 230.0,
        }

    def test_a_manual_invoice_stores_the_gross_total_and_books_the_vat_apart(
        self, tmp_path, monkeypatch,
    ):
        from istota.money.core.invoicing import create_manual_invoice
        from istota.money.work import get_invoice

        config_file, config, _rendered = TestPolishGeneration()._setup(
            tmp_path, monkeypatch, _vat_toml(),
        )
        result = create_manual_invoice(
            config=config, data_dir=tmp_path, accounting_path=tmp_path,
            invoice_output_dir=tmp_path / "invoices", client_key="gamma",
            lines=[
                {"service": "consulting", "qty": 2, "description": "Review"},
                {"description": "Licence", "amount": 300},
            ],
            config_path=config_file,
        )

        record = get_invoice(tmp_path, "INV-000001")
        assert record.tax["gross_total"] == f"{record.total:.2f}" == "676.50"
        assert result["total"] == 676.5
        assert record.income_lines == {
            "Income:Consulting": 250.0, "Income:Services": 300.0,
            "Liabilities:VAT:Payable": 126.5,
        }

    def test_a_manual_line_charges_the_vat_rate_entered_on_it(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import create_manual_invoice
        from istota.money.work import get_invoice

        config_file, config, rendered = TestPolishGeneration()._setup(
            tmp_path, monkeypatch, _vat_toml(),
        )
        create_manual_invoice(
            config=config, data_dir=tmp_path, accounting_path=tmp_path,
            invoice_output_dir=tmp_path / "invoices", client_key="gamma",
            lines=[
                {"description": "Szkolenie", "amount": 1000, "vat_rate": "8"},
                {"description": "Książka", "amount": 100, "vat_rate": "5"},
                {"description": "Eksport", "amount": 50, "vat_rate": "0"},
                {"description": "Licencja", "amount": 300},
            ],
            config_path=config_file,
        )

        tax = get_invoice(tmp_path, "INV-000001").tax
        assert [line["rate_code"] for line in tax["lines"]] == ["8", "5", "0_KR", "23"]
        assert [(g["rate_code"], g["vat"]) for g in tax["totals"]] == [
            ("8", "80.00"), ("5", "5.00"), ("0_KR", "0.00"), ("23", "69.00"),
        ]
        assert tax["gross_total"] == "1604.00"
        assert ">8%<" in rendered[0] and ">5%<" in rendered[0]

    def test_a_manual_lines_vat_rate_is_checked(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import create_manual_invoice

        config_file, config, _rendered = TestPolishGeneration()._setup(
            tmp_path, monkeypatch, _vat_toml(),
        )
        with pytest.raises(ValueError, match="VAT rate"):
            create_manual_invoice(
                config=config, data_dir=tmp_path, accounting_path=tmp_path,
                invoice_output_dir=tmp_path / "invoices", client_key="gamma",
                lines=[{"description": "Szkolenie", "amount": 1000, "vat_rate": "7"}],
                config_path=config_file,
            )
        with pytest.raises(ValueError, match="from the service"):
            create_manual_invoice(
                config=config, data_dir=tmp_path, accounting_path=tmp_path,
                invoice_output_dir=tmp_path / "invoices", client_key="gamma",
                lines=[{"service": "consulting", "qty": 1, "vat_rate": "8"}],
                config_path=config_file,
            )

    def test_a_manual_lines_vat_rate_gives_way_to_the_buyers_place(self, tmp_path, monkeypatch):
        """Abroad the treatment is np whatever the line says, as for a service's rate."""
        from istota.money.core.invoicing import create_manual_invoice
        from istota.money.work import get_invoice

        config_file, config, _rendered = TestPolishGeneration()._setup(
            tmp_path, monkeypatch, _vat_toml(),
        )
        create_manual_invoice(
            config=config, data_dir=tmp_path, accounting_path=tmp_path,
            invoice_output_dir=tmp_path / "invoices", client_key="alpine",
            lines=[{"description": "Szkolenie", "amount": 1000, "vat_rate": "8"}],
            config_path=config_file,
        )
        tax = get_invoice(tmp_path, "INV-000001").tax
        assert [line["rate_code"] for line in tax["lines"]] == ["np_I"]
        assert tax["vat_total"] == "0.00"

    def test_a_negative_invoice_keeps_its_negative_vat(self, tmp_path, monkeypatch):
        """The stored total stays the snapshot's gross for a correction below zero."""
        from istota.money.core.invoicing import create_manual_invoice
        from istota.money.work import get_invoice

        config_file, config, _rendered = TestPolishGeneration()._setup(
            tmp_path, monkeypatch, _vat_toml(),
        )
        create_manual_invoice(
            config=config, data_dir=tmp_path, accounting_path=tmp_path,
            invoice_output_dir=tmp_path / "invoices", client_key="gamma",
            lines=[{"description": "Correction", "amount": -100}], config_path=config_file,
        )
        record = get_invoice(tmp_path, "INV-000001")
        assert record.tax["gross_total"] == f"{record.total:.2f}" == "-123.00"
        assert record.income_lines == {
            "Income:Services": -100.0, "Liabilities:VAT:Payable": -23.0,
        }
        assert record.charges_vat

    def test_the_dry_run_previews_the_gross_total(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period

        polish = TestPolishGeneration()
        config_file, config, _rendered = polish._setup(tmp_path, monkeypatch, _vat_toml())
        polish._add(tmp_path, "gamma", 3)
        polish._add(tmp_path, "gamma", 2)

        (summary,) = generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, client_filter="gamma", dry_run=True,
        )
        assert summary["total"] == 2460.0

    def test_the_dry_run_names_vat_asked_of_an_unregistered_entity(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import InvoicesRefused, generate_invoices_for_period

        polish = TestPolishGeneration()
        config_file, config, _rendered = polish._setup(
            tmp_path, monkeypatch,
            _PL_TOML + '\n[clients.gamma]\nname = "Gamma Sp. z o.o."\nterms = 14\n'
            'country = "PL"\ntax_id = "1234563218"\ncurrency = "PLN"\nvat_treatment = "23"\n',
        )
        polish._add(tmp_path, "gamma", 3)

        with pytest.raises(InvoicesRefused) as caught:
            generate_invoices_for_period(
                config=config, config_path=config_file, accounting_path=tmp_path,
                data_dir=tmp_path, dry_run=True,
            )
        assert [r["error"] for r in caught.value.refused] == ["vat_charged_not_registered"]

    def test_an_invoice_without_vat_books_no_vat_line(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import get_invoice

        polish = TestPolishGeneration()
        config_file, config, _rendered = polish._setup(tmp_path, monkeypatch, _vat_toml())
        polish._add(tmp_path, "alpine", 3)
        generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, client_filter="alpine",
        )
        record = get_invoice(tmp_path, "INV-000001")
        assert record.total == 1000.0
        assert record.income_lines == {"Income:Consulting": 1000.0}


# =============================================================================
# Number series (spec money-currencies-and-eu-invoice-content, section 6)
# =============================================================================


# The table web/src/lib/money/numberPattern.test.ts reads too, so the field's
# copy of these rules fails beside this one when the two disagree.
_PATTERN_CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "web/src/lib/money/numberPatternCases.json")
    .read_text(encoding="utf-8")
)


def _case_id(case: dict) -> str:
    text = case["pattern"]
    return ascii(text if len(text) <= 40 else f"{text[:20]}...{len(text)} chars")


class TestNumberPattern:
    @pytest.mark.parametrize("case", _PATTERN_CASES["patterns"], ids=_case_id)
    def test_the_shared_table_of_verdicts(self, case):
        from istota.money.core import number_series

        assert number_series.pattern_error(case["pattern"]) == case["error"]

    @pytest.mark.parametrize("case", _PATTERN_CASES["could_render"], ids=_case_id)
    def test_the_shared_table_of_numbers_a_pattern_could_give(self, case):
        from istota.money.core import number_series

        assert number_series.could_render(case["pattern"], case["number"]) is case["expected"]

    def test_the_table_covers_every_refusal(self):
        """Each PatternError message the module can raise has a row, so a new rule gets one."""
        from istota.money.core import number_series
        from tests.support.drift import source_of

        raised = source_of(number_series).count("raise PatternError(")
        refusals = {
            case["error"].split(" is not ")[-1] if "is not" in case["error"] else case["error"]
            for case in _PATTERN_CASES["patterns"] if case["error"]
        }
        assert len(refusals) >= raised

    def test_render_and_series_key(self):
        from istota.money.core import number_series

        day = date(2027, 7, 31)
        assert number_series.render("FV/{seq}/{yyyy}", day, 7) == "FV/7/2027"
        assert number_series.render("{yyyy}{mm}-{seq:3}", day, 7) == "202707-007"
        assert number_series.series_key("jdg", "FV/{seq}/{yyyy}", day) == "jdg:2027"
        assert number_series.series_key("jdg", "{yyyy}{mm}-{seq}", day) == "jdg:2027-07"
        assert number_series.series_key("jdg", "FV/{seq}", day) == "jdg"

    def test_seq_of_reads_a_number_back_only_on_its_own_date(self):
        from istota.money.core import number_series

        assert number_series.seq_of("FV/{seq}/{yyyy}", "FV/7/2027", date(2027, 3, 1)) == 7
        assert number_series.seq_of("FV/{seq}/{yyyy}", "FV/7/2027", date(2028, 3, 1)) is None
        assert number_series.seq_of("FV/{seq:3}/{yyyy}", "FV/7/2027", date(2027, 3, 1)) is None
        assert number_series.seq_of("FV/{seq}/{yyyy}", "INV-000007", date(2027, 3, 1)) is None


_SERIES_TOML = (
    'invoice_output = "invoices"\n'
    'next_invoice_number = 5\n'
    'default_entity = "main"\n\n'
    '[companies.main]\nname = "Main Co"\n\n'
    '[companies.jdg]\nname = "JDG"\nnumber_pattern = "FV/{seq}/{yyyy}"\n\n'
    '[clients.acme]\nname = "Acme"\nterms = 30\n\n'
    '[clients.alpine]\nname = "Alpine"\nterms = 30\nentity = "jdg"\n\n'
    '[services.dev]\ndisplay_name = "Dev"\nrate = 100\ntype = "hours"\n'
)


def _series_setup(tmp_path, monkeypatch):
    from istota.money.core import invoicing as invoicing_mod

    config_file = tmp_path / "invoicing.toml"
    config_file.write_text(f'accounting_path = "{tmp_path}"\n' + _SERIES_TOML)

    def fake_pdf(html, output_path, **kwargs):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"%PDF-1.4")

    monkeypatch.setattr(invoicing_mod, "generate_invoice_html", lambda *a, **k: "<html></html>")
    monkeypatch.setattr(invoicing_mod, "generate_invoice_pdf", fake_pdf)
    return config_file, parse_invoicing_config(config_file)


def _series_row(tmp_path, number, issue, key="", seq=None, *, voided=False, entity="jdg"):
    from istota.money.work import create_invoice, write_transaction

    with write_transaction(tmp_path) as conn:
        create_invoice(
            conn, number=number, client="alpine", entity=entity, group_name="",
            issue_date=issue, total=1.0, entry_uids=[], pdf_path="",
            series_key=key, series_seq=seq,
        )
        if voided:
            conn.execute("UPDATE invoices SET status = 'voided' WHERE number = ?", (number,))


def _allocate(tmp_path, config, entity, issue, **kwargs):
    from istota.money.core.invoicing import allocate_number
    from istota.money.work import _reading

    with _reading(tmp_path) as conn:
        return allocate_number(
            conn, config, config.companies[entity], issue, data_dir=tmp_path, **kwargs,
        )


def _series_db(tmp_path, monkeypatch):
    """The series config saved in the store beside the work log, as in istota."""
    from istota.money import config_store
    from istota.money.work import ensure_store

    _, config = _series_setup(tmp_path, monkeypatch)
    db_path = ensure_store(tmp_path)
    config_store.save_invoicing(db_path, config)
    return db_path, config


class TestAllocateNumber:
    def test_a_series_starts_at_one_and_counts_voided_numbers(self, tmp_path, monkeypatch):
        _, config = _series_setup(tmp_path, monkeypatch)

        assert _allocate(tmp_path, config, "jdg", date(2027, 7, 31)) == ("FV/1/2027", "jdg:2027", 1)
        _series_row(tmp_path, "FV/1/2027", "2027-07-31", "jdg:2027", 1)
        _series_row(tmp_path, "FV/2/2027", "2027-08-31", "jdg:2027", 2, voided=True)

        assert _allocate(tmp_path, config, "jdg", date(2027, 9, 30)) == ("FV/3/2027", "jdg:2027", 3)

    def test_the_series_resets_yearly_and_a_backdated_issue_continues_its_year(
        self, tmp_path, monkeypatch,
    ):
        _, config = _series_setup(tmp_path, monkeypatch)
        for seq in range(1, 8):
            _series_row(tmp_path, f"FV/{seq}/2027", "2027-07-31", "jdg:2027", seq)

        assert _allocate(tmp_path, config, "jdg", date(2028, 1, 5)) == ("FV/1/2028", "jdg:2028", 1)
        _series_row(tmp_path, "FV/1/2028", "2028-01-05", "jdg:2028", 1)
        assert _allocate(tmp_path, config, "jdg", date(2027, 12, 30)) == ("FV/8/2027", "jdg:2027", 8)

    def test_a_number_taken_outside_the_series_is_skipped(self, tmp_path, monkeypatch):
        _, config = _series_setup(tmp_path, monkeypatch)
        _series_row(tmp_path, "FV/1/2027", "2027-01-10")

        assert _allocate(tmp_path, config, "jdg", date(2027, 7, 31)) == ("FV/2/2027", "jdg:2027", 2)

    def test_a_legacy_entity_takes_inv_numbers_above_the_counter(self, tmp_path, monkeypatch):
        _, config = _series_setup(tmp_path, monkeypatch)
        _series_row(tmp_path, "FV/99/2027", "2027-01-10", "jdg:2027", 99)

        assert _allocate(tmp_path, config, "main", date(2027, 7, 31)) == ("INV-000005", "", None)
        _series_row(tmp_path, "INV-000009", "2027-01-10")
        assert _allocate(tmp_path, config, "main", date(2027, 7, 31)) == ("INV-000010", "", None)

    def test_reserved_numbers_are_passed_over(self, tmp_path, monkeypatch):
        _, config = _series_setup(tmp_path, monkeypatch)

        assert _allocate(
            tmp_path, config, "jdg", date(2027, 7, 31), reserved={"jdg:2027": 4},
        )[0] == "FV/5/2027"
        assert _allocate(tmp_path, config, "main", date(2027, 7, 31), reserved={"": 7})[0] == (
            "INV-000008"
        )

    def test_the_series_position_is_unique_in_the_store(self, tmp_path, monkeypatch):
        _series_setup(tmp_path, monkeypatch)
        _series_row(tmp_path, "FV/1/2027", "2027-07-31", "jdg:2027", 1)

        with pytest.raises(sqlite3.IntegrityError):
            _series_row(tmp_path, "FV/01/2027", "2027-07-31", "jdg:2027", 1)
        # Legacy rows carry no position and never collide on it.
        _series_row(tmp_path, "INV-000001", "2027-07-31")
        _series_row(tmp_path, "INV-000002", "2027-07-31")

    def test_an_existing_database_gains_the_columns_and_the_index(self, tmp_path):
        from istota.money import db

        path = tmp_path / "money.db"
        db.init_db(path)
        with sqlite3.connect(path) as conn:
            columns = ", ".join(
                row[1] for row in conn.execute("PRAGMA table_info(invoices)")
                if row[1] not in ("series_key", "series_seq")
            )
            conn.execute(f"CREATE TABLE invoices_before AS SELECT {columns} FROM invoices")
            conn.execute("DROP TABLE invoices")
            conn.execute("ALTER TABLE invoices_before RENAME TO invoices")
            conn.execute(
                "INSERT INTO invoices (number, client, entity, issue_date, total, status, "
                "created_at) VALUES ('INV-000001', 'acme', 'co', '2026-03-31', 800, 'open', "
                "'2026-03-31T00:00:00')"
            )
        db.init_db(path)
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT series_key, series_seq FROM invoices").fetchone() == (
                "", None,
            )
            indexes = [row[1] for row in conn.execute("PRAGMA index_list(invoices)")]
            assert "idx_invoices_series" in indexes


class TestSeriesIssuing:
    def test_generation_numbers_each_entity_in_its_own_series(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry, get_invoice

        config_file, config = _series_setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "acme", "dev", qty=1)
        add_work_entry(tmp_path, "2026-03-10", "alpine", "dev", qty=2)
        add_work_entry(tmp_path, "2026-03-11", "alpine", "dev", qty=3, separate=True)

        results = generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path, data_dir=tmp_path,
        )

        year = date.today().year
        numbers = sorted(r["invoice_number"] for r in results)
        assert numbers == sorted(["INV-000005", f"FV/1/{year}", f"FV/2/{year}"])
        record = get_invoice(tmp_path, f"FV/2/{year}")
        assert (record.series_key, record.series_seq) == (f"jdg:{year}", 2)
        assert Path(record.pdf_path).name.startswith(f"Invoice-FV_2_{year}-")
        legacy = get_invoice(tmp_path, "INV-000005")
        assert (legacy.series_key, legacy.series_seq) == ("", None)
        assert Path(legacy.pdf_path).name.startswith("Invoice-000005-")
        assert parse_invoicing_config(config_file).next_invoice_number == 6

        import json

        from istota.money import work_export

        exported = json.loads(work_export.render(work_export.collect(tmp_path), "json"))
        places = {i["number"]: (i["series_key"], i["series_seq"]) for i in exported["invoices"]}
        assert places[f"FV/2/{year}"] == (f"jdg:{year}", 2)
        assert places["INV-000005"] == ("", None)

    def test_a_series_only_run_leaves_the_legacy_counter(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry

        config_file, config = _series_setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "alpine", "dev", qty=2)

        generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path, data_dir=tmp_path,
        )
        assert parse_invoicing_config(config_file).next_invoice_number == 5

    def test_a_dry_run_previews_consecutive_series_numbers(self, tmp_path, monkeypatch):
        from istota.money.core.invoicing import generate_invoices_for_period
        from istota.money.work import add_work_entry, list_invoices

        config_file, config = _series_setup(tmp_path, monkeypatch)
        add_work_entry(tmp_path, "2026-03-10", "alpine", "dev", qty=2)
        add_work_entry(tmp_path, "2026-03-11", "alpine", "dev", qty=3, separate=True)

        results = generate_invoices_for_period(
            config=config, config_path=config_file, accounting_path=tmp_path,
            data_dir=tmp_path, dry_run=True,
        )
        year = date.today().year
        assert sorted(r["invoice_number"] for r in results) == [f"FV/1/{year}", f"FV/2/{year}"]
        assert list_invoices(tmp_path) == []

    def test_concurrent_manual_issues_take_distinct_numbers(self, tmp_path, monkeypatch):
        import threading

        from istota.money.core.invoicing import create_manual_invoice
        from istota.money.work import list_invoices

        config_file, config = _series_setup(tmp_path, monkeypatch)
        results: list = []
        errors: list = []
        start = threading.Barrier(2)

        def issue():
            start.wait()
            try:
                results.append(create_manual_invoice(
                    config=config, data_dir=tmp_path, accounting_path=tmp_path,
                    invoice_output_dir=tmp_path / "invoices", client_key="alpine",
                    lines=[{"description": "x", "amount": 10}], config_path=config_file,
                ))
            except Exception as exc:  # surfaced by the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=issue) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        year = date.today().year
        assert errors == []
        assert sorted(r["invoice_number"] for r in results) == [f"FV/1/{year}", f"FV/2/{year}"]
        assert sorted(r.series_seq for r in list_invoices(tmp_path)) == [1, 2]
        assert parse_invoicing_config(config_file).next_invoice_number == 5

    def test_a_hand_assigned_number_that_fits_the_pattern_holds_its_place(
        self, tmp_path, monkeypatch,
    ):
        from istota.money.work import add_work_entry, get_invoice

        _, config = _series_db(tmp_path, monkeypatch)
        add_work_entry(
            tmp_path, "2027-03-10", "alpine", "dev", qty=1,
            invoice="FV/4/2027", invoice_date="2027-03-31",
        )
        add_work_entry(
            tmp_path, "2027-03-10", "alpine", "dev", qty=1,
            invoice="FV-odd", invoice_date="2027-03-31",
        )

        held = get_invoice(tmp_path, "FV/4/2027")
        assert (held.series_key, held.series_seq) == ("jdg:2027", 4)
        assert get_invoice(tmp_path, "FV-odd").series_key == ""
        assert _allocate(tmp_path, config, "jdg", date(2027, 4, 30))[0] == "FV/5/2027"


class TestNumberPatternStore:
    def test_a_bad_pattern_is_refused(self, tmp_path, monkeypatch):
        from istota.money import config_store

        db_path, _ = _series_db(tmp_path, monkeypatch)
        with pytest.raises(ValueError, match="invalid number_pattern.*exactly once"):
            config_store.upsert_company(db_path, "main", number_pattern="FV/{yyyy}")

    def test_another_entitys_pattern_is_refused(self, tmp_path, monkeypatch):
        from istota.money import config_store

        db_path, _ = _series_db(tmp_path, monkeypatch)
        with pytest.raises(ValueError, match="entity 'jdg' already numbers"):
            config_store.upsert_company(db_path, "main", number_pattern="FV/{seq}/{yyyy}")

    @pytest.mark.parametrize("pattern", ["FV_{seq}/{yyyy}", "FV_{seq:3}_{yyyy}"])
    def test_a_pattern_that_gives_another_entitys_pdf_names_is_refused(
        self, tmp_path, monkeypatch, pattern,
    ):
        from istota.money import config_store

        db_path, _ = _series_db(tmp_path, monkeypatch)
        with pytest.raises(ValueError, match="entity 'jdg' uses .* one PDF file name"):
            config_store.upsert_company(db_path, "main", number_pattern=pattern)
        config_store.upsert_company(db_path, "main", number_pattern="FV-{seq}/{yyyy}")

    def test_a_pattern_that_gives_an_issued_numbers_pdf_name_is_refused(
        self, tmp_path, monkeypatch,
    ):
        from istota.money import config_store

        db_path, _ = _series_db(tmp_path, monkeypatch)
        _series_row(tmp_path, "FV/1/2027", "2027-07-31", "jdg:2027", 1)
        config_store.upsert_company(db_path, "jdg", number_pattern="A/{seq}/{yyyy}")

        with pytest.raises(ValueError, match="PDF file name of FV/1/2027"):
            config_store.upsert_company(db_path, "main", number_pattern="FV_{seq}_{yyyy}")

    def test_a_recorded_invoices_pdf_is_not_called_an_orphan(self, tmp_path):
        from istota.money.core.invoicing import _refuse_taken_pdf_name
        from istota.money.work import create_invoice, ensure_store, write_transaction

        ensure_store(tmp_path)
        pdf = tmp_path / "invoices" / "Invoice-FV_1-07_31_2027.pdf"
        pdf.parent.mkdir()
        pdf.write_text("theirs")
        with write_transaction(tmp_path) as conn:
            create_invoice(
                conn, number="FV/1", client="alpine", entity="jdg", group_name="",
                issue_date="2027-07-31", total=1.0, entry_uids=[], pdf_path=str(pdf),
            )

        with pytest.raises(FileExistsError, match="invoice FV/1 already has a PDF") as caught:
            _refuse_taken_pdf_name(pdf, None, number="FV_1", data_dir=tmp_path)
        assert "move it aside" not in str(caught.value)

    def test_a_pattern_that_could_give_another_entitys_number_is_refused(
        self, tmp_path, monkeypatch,
    ):
        from istota.money import config_store

        db_path, _ = _series_db(tmp_path, monkeypatch)
        _series_row(tmp_path, "FV/12/2027", "2027-07-31", "jdg:2027", 12)

        with pytest.raises(ValueError, match="FV/12/2027"):
            config_store.upsert_company(db_path, "main", number_pattern="FV/{seq:2}/{yyyy}")
        # Saving the pattern the numbers came from is not a change of pattern.
        _, state = config_store.upsert_company(
            db_path, "jdg", number_pattern="FV/{seq}/{yyyy}", name="JDG renamed",
        )
        assert state == "updated"
        config_store.upsert_company(db_path, "jdg", number_pattern="F/{seq}/{yyyy}")

    def test_an_entitys_own_number_outside_its_series_still_refuses(self, tmp_path, monkeypatch):
        from istota.money import config_store

        db_path, _ = _series_db(tmp_path, monkeypatch)
        _series_row(tmp_path, "X/5/2027", "2027-07-31")

        with pytest.raises(ValueError, match="X/5/2027"):
            config_store.upsert_company(db_path, "jdg", number_pattern="X/{seq}/{yyyy}")

    def test_switching_back_to_the_pattern_of_the_entitys_own_series(self, tmp_path, monkeypatch):
        from istota.money import config_store

        db_path, config = _series_db(tmp_path, monkeypatch)
        _series_row(tmp_path, "FV/1/2027", "2027-07-31", "jdg:2027", 1)

        config_store.upsert_company(db_path, "jdg", number_pattern="F/{seq}/{yyyy}")
        config_store.upsert_company(db_path, "jdg", number_pattern="FV/{seq}/{yyyy}")

        assert config_store.load_invoicing(db_path).companies["jdg"].number_pattern == (
            "FV/{seq}/{yyyy}"
        )
        # The series goes on past the number it already holds.
        assert _allocate(tmp_path, config, "jdg", date(2027, 8, 31))[0] == "FV/2/2027"

    def test_a_whole_config_save_holds_the_same_rules(self, tmp_path, monkeypatch):
        from istota.money import config_store

        db_path, _ = _series_db(tmp_path, monkeypatch)
        config = config_store.load_invoicing(db_path)
        config.companies["main"].number_pattern = "FV/{seq}/{yyyy}"
        with pytest.raises(ValueError, match="already numbers"):
            config_store.save_invoicing(db_path, config)
        config.companies["main"].number_pattern = "{seq"
        with pytest.raises(ValueError, match="no closing"):
            config_store.save_invoicing(db_path, config)
        assert config_store.load_invoicing(db_path).companies["main"].number_pattern == ""
