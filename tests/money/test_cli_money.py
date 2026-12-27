"""Tests for istota.cli_money — operator-facing top-level CLI."""

from __future__ import annotations

import argparse
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

import pytest
import tomli

from istota import cli_money
from istota.money import config_store
from istota.money.cli import UserContext
from istota.money.core.models import EarnerInputs, TaxConfig


@pytest.fixture
def fake_ctx(tmp_path):
    """A UserContext rooted at tmp_path with an initialised DB."""
    data_dir = tmp_path / "money"
    db_path = data_dir / "data" / "money.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    config_store.init_db(db_path)
    return UserContext(data_dir=data_dir, ledgers=[], db_path=db_path)


@pytest.fixture
def patched_loader(fake_ctx):
    """Patch resolve_for_user → fake_ctx so CLI commands skip module gating."""
    with patch.object(
        cli_money, "_load_user_ctx", return_value=fake_ctx,
    ):
        yield fake_ctx


def _run(argv: list[str], istota_config=None) -> tuple[int, str, str]:
    """Build the argparse subparser, dispatch, capture output."""
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    cli_money.add_subparser(sub)
    args = parser.parse_args(argv)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli_money.dispatch(args, istota_config) or 0
    return rc, out.getvalue(), err.getvalue()


def _argparse_refusal(argv: list[str]) -> str:
    """Argparse's own stderr for an argv it refuses.

    ``_run`` cannot answer this: argparse raises ``SystemExit`` out of
    ``parse_args``, before the redirect ``_run`` sets up has anything to
    return. Asserting only on the exit code would also be vacuous, since a
    subcommand that does not exist at all is refused with the same 2 — so the
    caller matches on the message, which names the flag.
    """
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    cli_money.add_subparser(sub)
    err = io.StringIO()
    with redirect_stderr(err), pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2
    return err.getvalue()


def _json_objects(out: str):
    """Split a run of ``json.dumps(..., indent=2)`` objects back into dicts.

    ``rules list``, ``categories list`` and ``tags list`` print one object per
    row, the way ``monarch profile list``
    does, so a reader gets whole records rather than a table that has to drop
    columns.
    """
    decoder = json.JSONDecoder()
    text, index = out.strip(), 0
    while index < len(text):
        obj, end = decoder.raw_decode(text, index)
        yield obj
        index = end
        while index < len(text) and text[index] in " \t\r\n":
            index += 1


class TestClientMutations:
    def test_add_client_create_then_noop(self, patched_loader):
        rc, out, _ = _run([
            "money", "client", "add", "--user", "u1", "--key", "acme",
            "--name", "Acme Corp",
        ])
        assert rc == 0
        assert "STATE: created client key=acme" in out

        rc, out, _ = _run([
            "money", "client", "add", "--user", "u1", "--key", "acme",
            "--name", "Acme Corp",
        ])
        assert "STATE: noop" in out

    def test_update_client(self, patched_loader):
        _run(["money", "client", "add", "--user", "u1", "--key", "acme", "--name", "Acme"])
        rc, out, _ = _run([
            "money", "client", "update", "--user", "u1", "--key", "acme",
            "--terms", "NET 15",
        ])
        assert "STATE: updated" in out
        cfg = config_store.load_invoicing(patched_loader.db_path)
        assert cfg.clients["acme"].terms == "NET 15"

    def test_remove_client(self, patched_loader):
        _run(["money", "client", "add", "--user", "u1", "--key", "acme", "--name", "Acme"])
        rc, out, _ = _run([
            "money", "client", "remove", "--user", "u1", "--key", "acme",
        ])
        assert "STATE: removed" in out
        rc, out, _ = _run([
            "money", "client", "remove", "--user", "u1", "--key", "acme",
        ])
        assert "STATE: noop" in out

    def test_separate_json(self, patched_loader):
        rc, out, _ = _run([
            "money", "client", "add", "--user", "u1", "--key", "acme",
            "--name", "Acme",
            "--separate-json", '["consulting", "training"]',
        ])
        assert "STATE: created" in out
        cfg = config_store.load_invoicing(patched_loader.db_path)
        assert cfg.clients["acme"].separate == ["consulting", "training"]


class TestCompanyMutations:
    def test_company_lifecycle(self, patched_loader):
        rc, out, _ = _run([
            "money", "company", "add", "--user", "u1", "--key", "ochotona",
            "--name", "Ochotona",
        ])
        assert "STATE: created" in out
        rc, out, _ = _run([
            "money", "company", "remove", "--user", "u1", "--key", "ochotona",
        ])
        assert "STATE: removed" in out


class TestTaxFieldFlags:
    """The tax fields `core/vat.py` lists, settable here and checked by the store alone."""

    # Fabricated, checksum-valid NIPs.
    SELLER_NIP = "5260000005"
    BUYER_NIP = "1234563218"

    def test_every_tax_field_has_a_flag(self):
        from istota.money.core import vat

        for command, fields in (("company", vat.ENTITY_TAX_FIELDS),
                                ("client", vat.CLIENT_TAX_FIELDS),
                                ("service", vat.SERVICE_TAX_FIELDS)):
            for name in fields:
                flag = "--" + name.replace("_", "-")
                assert flag in _argparse_help(["money", command, "update", "--help"]), flag

    def test_an_entity_takes_its_tax_fields(self, patched_loader):
        rc, out, err = _run([
            "money", "company", "add", "--user", "u1", "--key", "jdg", "--name", "JDG",
            "--jurisdiction", "pl", "--tax-id", "526-000-00-05",
            "--vat-status", "registered", "--vat-id", f"PL{self.SELLER_NIP}",
            "--number-pattern", "FV/{seq}/{yyyy}", "--bank-iban", "PL00 1111",
            "--bank-swift", "TESTPLPW", "--business-start", "2027-07-01",
            "--exemption-basis", "art. 113 ust. 9", "--vat-account", "Liabilities:VAT:Due",
        ])
        assert rc == 0, err
        company = config_store.load_invoicing(patched_loader.db_path).companies["jdg"]
        # The store normalizes, as it does for the web form.
        assert (company.jurisdiction, company.tax_id) == ("PL", self.SELLER_NIP)
        assert company.vat_status == "registered"
        assert company.number_pattern == "FV/{seq}/{yyyy}"
        assert company.business_start == "2027-07-01"
        assert company.vat_account == "Liabilities:VAT:Due"

    def test_an_empty_value_clears_a_field(self, patched_loader):
        _run(["money", "company", "add", "--user", "u1", "--key", "jdg", "--name", "JDG",
              "--number-pattern", "FV/{seq}/{yyyy}"])
        rc, out, err = _run(["money", "company", "update", "--user", "u1", "--key", "jdg",
                             "--number-pattern", ""])
        assert rc == 0, err
        assert config_store.load_invoicing(
            patched_loader.db_path,
        ).companies["jdg"].number_pattern == ""

    @pytest.mark.parametrize("argv, message", [
        (["company", "add", "--key", "jdg", "--jurisdiction", "PL", "--tax-id", "5260000006"],
         "invalid tax_id"),
        (["company", "add", "--key", "jdg", "--number-pattern", "FV/{yyyy}"],
         "invalid number_pattern"),
        (["company", "add", "--key", "jdg", "--vat-status", "exempt"], "invalid vat_status"),
        (["client", "add", "--key", "krak", "--currency", "ZLOTY"], "invalid currency"),
        (["client", "add", "--key", "krak", "--invoice-language", "de"],
         "invalid invoice_language"),
        (["service", "add", "--key", "dev", "--pkwiu", "62-02"], "invalid pkwiu"),
        (["service", "add", "--key", "dev", "--ryczalt-rate", "11"], "invalid ryczalt_rate"),
    ])
    def test_a_bad_value_is_the_stores_refusal(self, patched_loader, argv, message):
        command, action, *rest = argv
        rc, _, err = _run(["money", command, action, "--user", "u1", *rest])
        assert rc != 0
        assert message in err
        cfg = config_store.load_invoicing(patched_loader.db_path)
        assert not (cfg.companies.get("jdg") or cfg.clients.get("krak") or cfg.services.get("dev"))

    def test_a_client_takes_its_tax_fields(self, patched_loader):
        rc, out, err = _run([
            "money", "client", "add", "--user", "u1", "--key", "krak", "--name", "Krak",
            "--country", "pl", "--tax-id", self.BUYER_NIP, "--no-is-business",
            "--currency", "eur", "--vat-treatment", "zw", "--invoice-language", "pl-en",
            "--vat-id", f"PL{self.BUYER_NIP}",
        ])
        assert rc == 0, err
        client = config_store.load_invoicing(patched_loader.db_path).clients["krak"]
        assert (client.country, client.tax_id, client.is_business) == ("PL", self.BUYER_NIP, False)
        assert (client.currency, client.vat_treatment, client.invoice_language) == (
            "EUR", "zw", "pl-en",
        )
        _run(["money", "client", "update", "--user", "u1", "--key", "krak", "--is-business"])
        assert config_store.load_invoicing(patched_loader.db_path).clients["krak"].is_business

    def test_a_service_takes_its_tax_fields(self, patched_loader):
        rc, out, err = _run([
            "money", "service", "add", "--user", "u1", "--key", "dev", "--display-name", "Dev",
            "--rate", "100", "--type", "hours", "--vat-rate", "8", "--unit", "godz.",
            "--pkwiu", "62.02.30.0", "--ryczalt-rate", "12",
        ])
        assert rc == 0, err
        service = config_store.load_invoicing(patched_loader.db_path).services["dev"]
        assert (service.vat_rate, service.unit, service.pkwiu, service.ryczalt_rate) == (
            "8", "godz.", "62.02.30.0", "12",
        )


def _argparse_help(argv: list[str]) -> str:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    cli_money.add_subparser(sub)
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(SystemExit):
        parser.parse_args(argv)
    return out.getvalue()


class TestServiceMutations:
    def test_service_create(self, patched_loader):
        rc, out, _ = _run([
            "money", "service", "add", "--user", "u1", "--key", "consulting",
            "--display-name", "Consulting", "--rate", "150", "--type", "hours",
        ])
        assert "STATE: created" in out
        cfg = config_store.load_invoicing(patched_loader.db_path)
        assert cfg.services["consulting"].rate == 150.0


class TestTax:
    def test_tax_set(self, patched_loader):
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1",
            "--tax-year", "2026", "--filing-status", "mfj",
            "--w2-income", "80000",
        ])
        assert "STATE: updated" in out
        loaded = config_store.load_tax(patched_loader.db_path)
        assert loaded.tax_year == 2026
        assert loaded.you.wages == 80000

    @pytest.mark.parametrize("status", ["mfs", "hoh"])
    def test_tax_set_takes_separate_and_head_of_household(self, patched_loader, status):
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1", "--filing-status", status,
        ])
        assert "STATE: updated" in out
        assert config_store.load_tax(patched_loader.db_path).filing_status == status

    def test_tax_set_refuses_a_status_outside_the_four(self, patched_loader):
        err = _argparse_refusal([
            "money", "tax", "set", "--user", "u1", "--filing-status", "qss",
        ])
        assert "--filing-status" in err

    def test_tax_schedule_takes_a_new_status(self, patched_loader):
        rc, out, _ = _run([
            "money", "tax", "schedule", "set", "--user", "u1", "--year", "2026",
            "--jurisdiction", "federal", "--filing-status", "hoh",
            "--standard-deduction", "24150",
        ])
        assert "STATE: created" in out
        rows = config_store.list_tax_schedules(patched_loader.db_path)
        assert rows[0]["filing_status"] == "hoh"

    def test_tax_set_noop(self, patched_loader):
        # Initial set produces an "updated" state (it's writing for the first time
        # against the loaded defaults).
        _run([
            "money", "tax", "set", "--user", "u1",
            "--tax-year", "2026", "--w2-income", "80000",
        ])
        # Re-running with no field changes against the loaded snapshot is a noop.
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1",
        ])
        assert "STATE: noop" in out

    def test_tax_rates_set(self, patched_loader):
        """`rates` carries the payroll scalars, which really are year-keyed."""
        rc, out, _ = _run([
            "money", "tax", "rates", "set", "--user", "u1", "--year", "2026",
            "--ss-wage-base", "184500",
            "--ss-rate", "0.124",
        ])
        assert "STATE: created" in out
        rates = config_store.list_tax_year_rates(patched_loader.db_path)
        assert rates[0]["tax_year"] == 2026
        assert rates[0]["ss_wage_base"] == 184500

    def test_tax_schedule_set_and_remove(self, patched_loader):
        """Brackets and deductions are keyed on year + jurisdiction + status."""
        rc, out, _ = _run([
            "money", "tax", "schedule", "set", "--user", "u1", "--year", "2026",
            "--jurisdiction", "CA", "--filing-status", "mfj",
            "--standard-deduction", "10726",
            "--brackets-json", "[[0, 0.01], [21428, 0.02]]",
        ])
        assert "STATE: created" in out
        rows = config_store.list_tax_schedules(patched_loader.db_path)
        assert rows[0]["jurisdiction"] == "CA"
        assert rows[0]["filing_status"] == "mfj"
        assert rows[0]["brackets"] == [[0, 0.01], [21428, 0.02]]

        rc, out, _ = _run([
            "money", "tax", "schedule", "remove", "--user", "u1",
            "--year", "2026", "--jurisdiction", "CA", "--filing-status", "mfj",
        ])
        assert "STATE: removed" in out
        assert config_store.list_tax_schedules(patched_loader.db_path) == []

    def test_tax_schedule_rejects_unknown_jurisdiction(self, patched_loader):
        rc, _, err = _run([
            "money", "tax", "schedule", "set", "--user", "u1", "--year", "2026",
            "--jurisdiction", "Narnia", "--filing-status", "mfj",
            "--standard-deduction", "1",
        ])
        assert rc == 2
        assert "unknown jurisdiction" in err

    def test_tax_set_state(self, patched_loader):
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1", "--state", "ny",
        ])
        assert "STATE: updated" in out
        assert config_store.load_tax(patched_loader.db_path).state == "NY"

    def test_tax_pattern_add_remove(self, patched_loader):
        config_store.add_tax_pattern(patched_loader.db_path, "se_income", "Income:Consulting")
        rc, out, _ = _run([
            "money", "tax", "pattern", "add", "--user", "u1",
            "--kind", "se_income", "--pattern", "Income:Side",
        ])
        assert "STATE: created" in out
        rc, out, _ = _run([
            "money", "tax", "pattern", "add", "--user", "u1",
            "--kind", "se_income", "--pattern", "Income:Side",
        ])
        assert "STATE: noop" in out
        rc, out, _ = _run([
            "money", "tax", "pattern", "remove", "--user", "u1",
            "--kind", "se_income", "--pattern", "Income:Side",
        ])
        assert "STATE: removed" in out


class TestMonarch:
    def test_profile_lifecycle(self, patched_loader):
        rc, out, _ = _run([
            "money", "monarch", "profile", "add", "--user", "u1",
            "--name", "acme", "--ledger", "acme",
        ])
        assert "STATE: created" in out
        rc, out, _ = _run([
            "money", "monarch", "profile", "update", "--user", "u1",
            "--name", "acme", "--lookback-days", "60",
        ])
        assert "STATE: updated" in out
        rc, out, _ = _run([
            "money", "monarch", "profile", "remove", "--user", "u1",
            "--name", "acme",
        ])
        assert "STATE: removed" in out

    def test_account_map_set_unset(self, patched_loader):
        _run([
            "money", "monarch", "profile", "add", "--user", "u1",
            "--name", "acme", "--ledger", "acme",
        ])
        rc, out, _ = _run([
            "money", "monarch", "account-map", "set", "--user", "u1",
            "--profile", "acme",
            "--monarch-name", "Acme Visa",
            "--account", "Liabilities:Visa",
        ])
        assert "STATE: created" in out
        rc, out, _ = _run([
            "money", "monarch", "account-map", "unset", "--user", "u1",
            "--profile", "acme",
            "--monarch-name", "Acme Visa",
        ])
        assert "STATE: removed" in out

    def test_global_account_map(self, patched_loader):
        rc, out, _ = _run([
            "money", "monarch", "account-map", "set", "--user", "u1",
            "--global",
            "--monarch-name", "Bank", "--account", "Assets:Bank",
        ])
        assert "STATE: created" in out

    def test_tag_filter_add(self, patched_loader):
        _run([
            "money", "monarch", "profile", "add", "--user", "u1",
            "--name", "acme", "--ledger", "acme",
        ])
        rc, out, _ = _run([
            "money", "monarch", "tag-filter", "add", "--user", "u1",
            "--profile", "acme",
            "--kind", "include", "--tag", "Biz",
        ])
        assert "STATE: created" in out


class TestConfigImportExport:
    def test_export_import_round_trip(self, patched_loader, tmp_path):
        # Seed some data
        _run(["money", "client", "add", "--user", "u1", "--key", "acme",
              "--name", "Acme"])
        _run(["money", "company", "add", "--user", "u1", "--key", "ochotona",
              "--name", "Ochotona"])
        _run(["money", "service", "add", "--user", "u1", "--key", "consulting",
              "--display-name", "Consulting", "--rate", "150"])

        export_path = tmp_path / "exported.toml"
        rc, out, _ = _run([
            "money", "config", "export", "--user", "u1",
            "--section", "invoicing", "--file", str(export_path),
        ])
        assert rc == 0
        assert export_path.exists()
        text = export_path.read_text()
        assert "[clients.acme]" in text
        assert "[companies.ochotona]" in text
        assert "[services.consulting]" in text

    def test_import_dry_run_writes_nothing(self, patched_loader, tmp_path):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text(
            'next_invoice_number = 5\n[clients.foo]\nname = "Foo"\n',
        )
        rc, out, _ = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "invoicing",
            "--dry-run",
        ])
        assert rc == 0
        assert "STATE: created client key=foo" in out
        cfg = config_store.load_invoicing(patched_loader.db_path)
        assert "foo" not in cfg.clients

    def test_import_actually_writes(self, patched_loader, tmp_path):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text('[clients.foo]\nname = "Foo"\n')
        rc, _, _ = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "invoicing",
        ])
        assert rc == 0
        cfg = config_store.load_invoicing(patched_loader.db_path)
        assert "foo" in cfg.clients

    def test_show_toml(self, patched_loader):
        _run(["money", "client", "add", "--user", "u1", "--key", "acme",
              "--name", "Acme"])
        rc, out, _ = _run([
            "money", "config", "show", "--user", "u1", "--section", "invoicing",
        ])
        assert rc == 0
        assert "[clients.acme]" in out
        assert 'name = "Acme"' in out

    def test_diff(self, patched_loader, tmp_path):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text('[clients.foo]\nname = "Foo"\n')
        rc, out, _ = _run([
            "money", "config", "diff", "--user", "u1",
            "--file", str(toml_path),
        ])
        assert rc == 0
        assert "STATE: created client key=foo" in out


# =============================================================================
# Regression tests from mulder/scully review
# =============================================================================


class TestStrictMode:
    """Scully Bug 1: --strict actually rejects unknown TOML keys."""

    def test_strict_rejects_unknown_key(self, patched_loader, tmp_path):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text(
            'next_invoice_number = 5\n'
            'unknown_top_key = "X"\n'
            '[clients.foo]\nname = "Foo"\n'
        )
        rc, out, err = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "invoicing", "--strict",
        ])
        assert rc == 2
        assert "unknown" in err.lower()

    def test_non_strict_warns_but_succeeds(self, patched_loader, tmp_path):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text(
            '[clients.foo]\nname = "Foo"\nbogus_field = 1\n'
        )
        rc, out, err = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "invoicing",
        ])
        assert rc == 0
        assert "warning" in err.lower()


class TestMergeModePreservesScalars:
    """Scully Bug 2: merge-mode import doesn't clobber existing scalars."""

    def test_existing_currency_preserved(self, patched_loader, tmp_path):
        # Seed an existing setting via the API path.
        from istota.money import config_store
        cfg = config_store.load_invoicing(patched_loader.db_path)
        cfg.currency = "EUR"
        cfg.next_invoice_number = 999
        config_store.save_invoicing(patched_loader.db_path, cfg)

        # Import a TOML that doesn't mention currency or next_invoice_number.
        toml_path = tmp_path / "in.toml"
        toml_path.write_text('[clients.foo]\nname = "Foo"\n')
        rc, _, _ = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "invoicing",
        ])
        assert rc == 0
        loaded = config_store.load_invoicing(patched_loader.db_path)
        assert loaded.currency == "EUR"
        assert loaded.next_invoice_number == 999
        assert "foo" in loaded.clients

    def test_replace_mode_does_overwrite(self, patched_loader, tmp_path):
        from istota.money import config_store
        cfg = config_store.load_invoicing(patched_loader.db_path)
        cfg.currency = "EUR"
        config_store.save_invoicing(patched_loader.db_path, cfg)
        toml_path = tmp_path / "in.toml"
        toml_path.write_text('[clients.foo]\nname = "Foo"\n')
        _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "invoicing", "--replace",
        ])
        loaded = config_store.load_invoicing(patched_loader.db_path)
        # --replace truncates collections; scalars not mentioned go back to defaults.
        assert loaded.currency == "USD"

    def test_existing_tax_w2_preserved(self, patched_loader, tmp_path):
        from istota.money import config_store
        existing = config_store.load_tax(patched_loader.db_path)
        existing.tax_year = 2026
        existing.you.wages = 80000
        existing.filing_status = "single"
        config_store.save_tax(patched_loader.db_path, existing)

        toml_path = tmp_path / "in.toml"
        toml_path.write_text('[tax]\ntax_year = 2027\n')
        rc, _, _ = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "tax",
        ])
        assert rc == 0
        loaded = config_store.load_tax(patched_loader.db_path)
        assert loaded.tax_year == 2027
        # Untouched
        assert loaded.you.wages == 80000
        assert loaded.filing_status == "single"

    def test_existing_monarch_sync_preserved(self, patched_loader, tmp_path):
        from istota.money import config_store
        existing = config_store.load_monarch(patched_loader.db_path)
        existing.sync.lookback_days = 99
        config_store.save_monarch(patched_loader.db_path, existing)

        toml_path = tmp_path / "in.toml"
        toml_path.write_text(
            '[monarch.profiles.acme]\nledger = "acme"\n'
        )
        rc, _, _ = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "monarch",
        ])
        assert rc == 0
        loaded = config_store.load_monarch(patched_loader.db_path)
        assert loaded.sync.lookback_days == 99
        assert any(p.name == "acme" for p in loaded.profiles)


class TestCombinedImport:
    """Mulder P1 #3: combined-form file with [invoicing][tax][monarch] wrappers."""

    def test_combined_imports_invoicing(self, patched_loader, tmp_path):
        from istota.money import config_store
        toml_path = tmp_path / "combined.toml"
        toml_path.write_text(
            '[invoicing]\n'
            '[invoicing.clients.foo]\nname = "Foo"\n'
            '[tax]\ntax_year = 2027\n'
            '[monarch.profiles.x]\nledger = "x"\n'
        )
        rc, out, _ = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path),
        ])
        assert rc == 0
        # All three sections processed.
        assert "section=invoicing" in out
        assert "section=tax" in out
        assert "section=monarch" in out
        cfg = config_store.load_invoicing(patched_loader.db_path)
        assert "foo" in cfg.clients
        tax = config_store.load_tax(patched_loader.db_path)
        assert tax.tax_year == 2027
        mon = config_store.load_monarch(patched_loader.db_path)
        assert any(p.name == "x" for p in mon.profiles)

    def test_combined_with_both_forms_errors(self, patched_loader, tmp_path):
        toml_path = tmp_path / "ambiguous.toml"
        toml_path.write_text(
            '[invoicing]\n'
            '[invoicing.clients.foo]\nname = "Foo"\n'
            '[clients.bar]\nname = "Bar"\n'  # bare clients alongside [invoicing]
        )
        rc, _, err = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "invoicing",
        ])
        assert rc == 2
        assert "wrapper" in err.lower() or "bare" in err.lower()


class TestOperationalPassthrough:
    """`istota money <op>` forwards accounting operations to the money Click tree."""

    def test_pop_user_space_separated(self):
        user, rest = cli_money._pop_user(["generate", "-u", "alice", "--dry-run"])
        assert user == "alice"
        assert rest == ["generate", "--dry-run"]

    def test_pop_user_long_and_equals(self):
        assert cli_money._pop_user(["list", "--user", "bob"]) == ("bob", ["list"])
        assert cli_money._pop_user(["list", "--user=bob"]) == ("bob", ["list"])

    def test_pop_user_attached_short(self):
        assert cli_money._pop_user(["list", "-ubob"]) == ("bob", ["list"])

    def test_pop_user_absent(self):
        assert cli_money._pop_user(["list", "--ledger", "main"]) == (
            None, ["list", "--ledger", "main"],
        )

    def test_operational_requires_user(self):
        rc, _, err = _run(["money", "list"])
        assert rc == 2
        assert "--user/-u is required" in err

    def test_forwards_command_and_strips_user(self, patched_loader):
        """The subcommand name + remaining args reach the Click tree; -u is pulled out."""
        captured = {}

        def fake_invoke(istota_config, user_id, click_args):
            captured["user"] = user_id
            captured["args"] = click_args
            return 0

        with patch.object(cli_money, "_invoke_money_cli", side_effect=fake_invoke):
            rc, _, _ = _run([
                "money", "invoice", "generate", "-u", "alice", "--dry-run",
            ])
        assert rc == 0
        assert captured["user"] == "alice"
        assert captured["args"] == ["invoice", "generate", "--dry-run"]

    def test_end_to_end_work_list_empty(self, patched_loader):
        """A real forward through the Click tree returns JSON for an empty workspace."""
        import json

        rc, out, err = _run(["money", "work", "list", "-u", "u1"], istota_config=object())
        assert rc == 0, err
        payload = json.loads(out)
        assert payload["status"] == "ok"

    def test_dispatch_operational_options_first(self, patched_loader):
        """The main() peel path: command + options-first args, -u extracted."""
        captured = {}

        def fake_invoke(istota_config, user_id, click_args):
            captured["user"] = user_id
            captured["args"] = click_args
            return 0

        with patch.object(cli_money, "_invoke_money_cli", side_effect=fake_invoke):
            rc = cli_money.dispatch_operational(
                "list", ["-u", "alice", "--account", "Foo"], object(),
            )
        assert rc == 0
        assert captured["user"] == "alice"
        assert captured["args"] == ["list", "--account", "Foo"]

    def test_dispatch_operational_requires_user(self):
        rc = cli_money.dispatch_operational("balances", ["--account", "Foo"], object())
        assert rc == 2

    @pytest.mark.parametrize("command,flag,args", [
        ("lots", "money_tax", ["AAPL"]),
        ("wash-sales", "money_wash_sales", []),
    ])
    def test_experimental_gate_reads_the_operator_config(
        self, patched_loader, monkeypatch, tmp_path, command, flag, args,
    ):
        """The operator's shell has no ISTOTA_EXPERIMENTAL_FEATURES; the flag
        in config.toml is what `istota experimental list` reports as on."""
        from istota.config import Config, ExperimentalConfig

        monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
        monkeypatch.setattr("istota.money.load_user_secrets", lambda *a, **k: None)

        def run(features):
            config = Config(
                db_path=tmp_path / "istota.db",
                experimental=ExperimentalConfig(features=features),
            )
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                cli_money.dispatch_operational(command, ["-u", "alice", *args], config)
            return out.getvalue() + err.getvalue()

        assert "not enabled on this instance" in run([])
        assert "not enabled on this instance" not in run([flag])

    def test_is_operational(self):
        assert cli_money.is_operational("invoice")
        assert cli_money.is_operational("list")
        assert not cli_money.is_operational("client")
        assert not cli_money.is_operational("config")


class TestCliDeleteGuards:
    """The reference guards are enforced here too, not only in the web route.

    The skill body tells the agent a referenced service cannot be deleted, and
    the agent's reach is `istota money service remove` — so the guard has to
    live below both surfaces or the documented contract is false where it
    matters most.
    """

    def test_referenced_service_refused(self, patched_loader):
        from istota.money.work import add_work_entry

        _run([
            "money", "service", "add", "--user", "u1", "--key", "dev",
            "--display-name", "Dev", "--rate", "150",
        ])
        add_work_entry(patched_loader.data_dir, "2026-03-01", "acme", "dev", qty=2)

        rc, _, err = _run(["money", "service", "remove", "--user", "u1", "--key", "dev"])
        assert rc == 2
        assert "work entr" in err
        assert "dev" in config_store.load_invoicing(patched_loader.db_path).services

    def test_unreferenced_service_removed(self, patched_loader):
        _run([
            "money", "service", "add", "--user", "u1", "--key", "design",
            "--display-name", "Design", "--rate", "90",
        ])
        rc, out, _ = _run(["money", "service", "remove", "--user", "u1", "--key", "design"])
        assert rc == 0
        assert "STATE: removed" in out

    def test_referenced_entity_refused(self, patched_loader):
        _run(["money", "company", "add", "--user", "u1", "--key", "oldco", "--name", "Old"])
        _run(["money", "company", "add", "--user", "u1", "--key", "newco", "--name", "New"])
        _run([
            "money", "client", "add", "--user", "u1", "--key", "acme",
            "--name", "Acme", "--entity", "oldco",
        ])

        rc, _, err = _run(["money", "company", "remove", "--user", "u1", "--key", "oldco"])
        assert rc == 2
        assert "acme" in err
        assert "oldco" in config_store.load_invoicing(patched_loader.db_path).companies

    def test_client_remove_is_still_unguarded(self, patched_loader):
        """The soft case — entries and invoices survive a missing client."""
        from istota.money.work import add_work_entry

        _run(["money", "client", "add", "--user", "u1", "--key", "acme", "--name", "Acme"])
        add_work_entry(patched_loader.data_dir, "2026-03-01", "acme", "dev", qty=2)

        rc, out, _ = _run(["money", "client", "remove", "--user", "u1", "--key", "acme"])
        assert rc == 0
        assert "STATE: removed" in out


class TestCliClientKeyCase:
    """Work entries store the client lowercased, so a mixed-case config key
    matches none of them and the client's work is silently never billed."""

    def test_mixed_case_client_key_refused(self, patched_loader):
        rc, _, err = _run([
            "money", "client", "add", "--user", "u1", "--key", "Acme", "--name", "Acme",
        ])
        assert rc == 2
        assert "lowercase" in err
        assert "Acme" not in config_store.load_invoicing(patched_loader.db_path).clients

    def test_lowercase_key_accepted(self, patched_loader):
        rc, out, _ = _run([
            "money", "client", "add", "--user", "u1", "--key", "acme", "--name", "Acme",
        ])
        assert rc == 0
        assert "STATE: created" in out


class TestTransactionRules:
    """``istota money rules`` — the operator front end over the v2 rules.

    A third surface over the same accessors the HTTP routes and the web
    section use, so what it has to agree with them about is validation and
    error text. What it adds is the ``--when`` / ``--then`` grammar, shared
    with the skill's ``transaction-rules set``.
    """

    GITHUB = [
        "--when", "description:contains:GITHUB",
        "--then", "rename:GitHub",
        "--then", "category:Food › Groceries",
        "--then", "tags:business,software",
    ]

    def _add(self, extra: list[str] | None = None, source: str = "monarch-api"):
        return _run([
            "money", "rules", "add", "--user", "u1", "--source", source,
            *(extra if extra is not None else self.GITHUB),
        ])

    def _user_rules(self, ctx) -> list[dict]:
        return config_store.list_transaction_rules(ctx.db_path, origin="user")

    def _groceries_id(self, ctx) -> int:
        return next(
            c["id"] for c in config_store.list_categories(ctx.db_path)
            if c["label"] == "Food › Groceries"
        )

    def test_add_writes_every_clause_in_order(self, patched_loader):
        rc, out, err = self._add()
        assert rc == 0, err
        (rule,) = self._user_rules(patched_loader)
        assert f"STATE: created rule id={rule['id']}" in out
        assert rule["source"] == "monarch-api"
        assert rule["origin"] == "user"
        assert rule["conditions"] == [
            {"field": "description", "op": "contains", "value": "GITHUB"},
        ]
        assert rule["actions"] == [
            {"type": "rename", "payee": "GitHub"},
            {"type": "category", "category_id": self._groceries_id(patched_loader)},
            {"type": "tags", "add": ["business", "software"]},
        ]
        assert {t["name"] for t in config_store.list_tags(patched_loader.db_path)} >= {
            "business", "software",
        }

    def test_hint_is_set_by_add_and_cleared_by_update(self, patched_loader):
        rc, _, err = self._add([*self.GITHUB, "--hint"])
        assert rc == 0, err
        (rule,) = self._user_rules(patched_loader)
        assert rule["hint"] is True
        rc, _, err = _run([
            "money", "rules", "update", "--user", "u1", "--id", str(rule["id"]),
            "--priority", "40",
        ])
        assert rc == 0, err
        assert config_store.get_transaction_rule(patched_loader.db_path, rule["id"])["hint"]
        rc, _, err = _run([
            "money", "rules", "update", "--user", "u1", "--id", str(rule["id"]), "--no-hint",
        ])
        assert rc == 0, err
        assert not config_store.get_transaction_rule(patched_loader.db_path, rule["id"])["hint"]

    def test_the_state_line_names_types_and_never_values(self, patched_loader):
        rc, out, _ = self._add()
        assert rc == 0
        assert "conditions=description" in out
        assert "actions=rename,category,tags" in out
        assert "GITHUB" not in out
        assert "GitHub" not in out

    def test_every_condition_and_action_shape_parses(self, patched_loader):
        rc, _, err = self._add([
            "--when", "payee:starts_with:Acme: Inc",
            "--when", "amount:between:10..50.5",
            "--when", "direction:is:debit",
            "--then", "skip:Business",
            "--then", "book:posting:Expenses:Business:Software",
            "--then", "book:business:contra:Liabilities:Visa",
            "--then", "notes:Annual plan",
            "--name", "Acme software", "--priority", "40", "--note", "why",
            "--disabled",
        ])
        assert rc == 0, err
        (rule,) = self._user_rules(patched_loader)
        assert rule["conditions"] == [
            {"field": "payee", "op": "starts_with", "value": "Acme: Inc"},
            {"field": "amount", "op": "between", "value": {"min": "10", "max": "50.5"}},
            {"field": "direction", "op": "is", "value": "debit"},
        ]
        assert rule["actions"] == [
            {"type": "skip", "ledger": "business"},
            {"type": "book", "ledger": "", "slot": "posting",
             "account": "Expenses:Business:Software"},
            {"type": "book", "ledger": "business", "slot": "contra",
             "account": "Liabilities:Visa"},
            {"type": "notes", "notes": "Annual plan"},
        ]
        assert (rule["name"], rule["priority"], rule["note"], rule["enabled"]) == (
            "Acme software", 40, "why", False,
        )

    def test_a_split_action_is_written_and_its_part_tags_created(self, patched_loader):
        rc, out, err = self._add([
            "--when", "description:contains:VERIZON",
            "--then", "split:50%;tags=Studio-Work|rest;category=Food › Groceries",
        ])
        assert rc == 0, err
        (rule,) = self._user_rules(patched_loader)
        assert rule["actions"] == [{"type": "split", "parts": [
            {"percent": "50", "tags": ["studio-work"]},
            {"rest": True, "category_id": self._groceries_id(patched_loader)},
        ]}]
        assert "actions=split(2)" in out
        assert "VERIZON" not in out
        tags = {t["name"]: t for t in config_store.list_tags(patched_loader.db_path)}
        assert tags["studio-work"]["rule_count"] == 1

    def test_a_bad_split_part_is_named_by_action_and_part(self, patched_loader):
        rc, out, err = self._add([
            "--when", "description:contains:VERIZON",
            "--then", "rename:Phone",
            "--then", "split:rest|150%",
        ])
        assert rc == 2
        assert "--then 2, part 2: a percent is at most 100" in err
        assert "150" not in err.replace("--then 2, part 2", "")
        assert out.strip() == ""
        assert self._user_rules(patched_loader) == []

    def test_a_malformed_when_is_named_by_position(self, patched_loader):
        rc, out, err = self._add([
            "--when", "description:contains:GITHUB",
            "--when", "payee-GITHUB",
            "--then", "skip",
        ])
        assert rc == 2
        assert "--when 2:" in err
        assert "FIELD:OP:VALUE" in err
        assert "GITHUB" not in err
        assert out.strip() == ""
        assert self._user_rules(patched_loader) == []

    def test_a_validator_refusal_is_named_by_position_too(self, patched_loader):
        """The engine's own refusal carries `conditions[1].op`; the operator
        typed clauses, so the message has to point at the second `--when`."""
        rc, _, err = self._add([
            "--when", "description:contains:GITHUB",
            "--when", "amount:contains:20",
            "--then", "skip",
        ])
        assert rc == 2
        assert "--when 2:" in err
        assert "amount takes one of" in err

    def test_a_malformed_then_is_named_by_position(self, patched_loader):
        rc, _, err = self._add([
            "--when", "description:contains:GITHUB",
            "--then", "rename:GitHub",
            "--then", "launch:rockets",
        ])
        assert rc == 2
        assert "--then 2:" in err
        assert "rockets" not in err

    def test_a_bad_account_is_refused_without_echoing_it(self, patched_loader):
        rc, _, err = self._add([
            "--when", "description:contains:GITHUB",
            "--then", "book:posting:expenses:nope",
        ])
        assert rc == 2
        assert "--then 1:" in err
        assert "expenses:nope" not in err
        assert self._user_rules(patched_loader) == []

    def test_a_between_without_its_range_is_refused(self, patched_loader):
        rc, _, err = self._add([
            "--when", "amount:between:20", "--then", "skip",
        ])
        assert rc == 2
        assert "--when 1:" in err
        assert "MIN..MAX" in err

    def test_an_ambiguous_category_names_the_candidates(self, patched_loader):
        """Three seeded categories are called Insurance. The label alone picks
        none of them; the refusal lists their ids and asks for the group."""
        insurance = sorted(
            c["id"] for c in config_store.list_categories(patched_loader.db_path)
            if c["name"] == "Insurance"
        )
        assert len(insurance) == 3
        rc, _, err = self._add([
            "--when", "description:contains:POLICY", "--then", "category:Insurance",
        ])
        assert rc == 2
        assert "--then 1:" in err
        assert ", ".join(str(i) for i in insurance) in err
        assert "Group › Name" in err

    def test_a_category_resolves_by_group_and_name_in_either_spelling(
        self, patched_loader,
    ):
        housing = next(
            c["id"] for c in config_store.list_categories(patched_loader.db_path)
            if c["label"] == "Housing › Insurance"
        )
        rc, _, err = self._add([
            "--when", "description:contains:POLICY",
            "--then", "category:housing > insurance",
        ])
        assert rc == 0, err
        (rule,) = self._user_rules(patched_loader)
        assert rule["actions"] == [{"type": "category", "category_id": housing}]

    def test_a_category_name_alone_resolves_when_it_is_unique(self, patched_loader):
        rc, _, err = self._add([
            "--when", "description:contains:MARKET", "--then", "category:groceries",
        ])
        assert rc == 0, err
        (rule,) = self._user_rules(patched_loader)
        assert rule["actions"][0]["category_id"] == self._groceries_id(patched_loader)

    def test_an_unknown_category_is_refused(self, patched_loader):
        rc, _, err = self._add([
            "--when", "description:contains:MARKET", "--then", "category:Nowhere",
        ])
        assert rc == 2
        assert "--then 1:" in err
        assert "Nowhere" not in err

    def test_the_source_must_be_chosen_rather_than_defaulted_into(
        self, patched_loader,
    ):
        err = _argparse_refusal([
            "money", "rules", "add", "--user", "u1", *self.GITHUB,
        ])
        assert "the following arguments are required" in err
        assert "--source" in err.split("the following arguments are required")[1]

    def test_the_any_source_is_reachable_as_an_empty_string(self, patched_loader):
        rc, _, err = self._add(source="")
        assert rc == 0, err
        assert self._user_rules(patched_loader)[0]["source"] == ""

    def test_a_duplicate_names_the_existing_id_and_not_the_value(
        self, patched_loader,
    ):
        self._add()
        existing = self._user_rules(patched_loader)[0]["id"]
        rc, _, err = self._add([
            "--when", "description:contains:GITHUB", "--then", "notes:Other",
        ])
        assert rc == 2
        assert f"id {existing}" in err
        assert "GITHUB" not in err

    def test_update_replaces_only_the_lists_the_argv_names(self, patched_loader):
        self._add([*self.GITHUB, "--note", "keep me", "--priority", "30"])
        rule = self._user_rules(patched_loader)[0]
        rc, out, err = _run([
            "money", "rules", "update", "--user", "u1", "--id", str(rule["id"]),
            "--then", "notes:Hosting",
        ])
        assert rc == 0, err
        assert f"STATE: updated rule id={rule['id']}" in out
        after = config_store.get_transaction_rule(patched_loader.db_path, rule["id"])
        assert after["actions"] == [{"type": "notes", "notes": "Hosting"}]
        assert after["conditions"] == rule["conditions"]
        assert (after["note"], after["priority"], after["source"]) == (
            "keep me", 30, "monarch-api",
        )

    def test_update_keeps_a_falsy_value_the_argv_named(self, patched_loader):
        """`''` is "any source" and `0` a legal priority, so a builder testing
        truthiness would drop both and leave the stored value standing."""
        self._add([*self.GITHUB, "--note", "drop me"])
        rule_id = self._user_rules(patched_loader)[0]["id"]
        rc, _, err = _run([
            "money", "rules", "update", "--user", "u1", "--id", str(rule_id),
            "--source", "", "--priority", "0", "--note", "",
        ])
        assert rc == 0, err
        after = config_store.get_transaction_rule(patched_loader.db_path, rule_id)
        assert (after["source"], after["priority"], after["note"]) == ("", 0, "")

    def test_update_can_switch_a_rule_off_and_back_on(self, patched_loader):
        """`--enabled-only` drops the switched-off rule and keeps the other,
        so an inverted flag cannot pass by printing nothing."""
        self._add()
        self._add(["--when", "payee:iexact:Hosting Co", "--then", "notes:Hosting"])
        first, second = (r["id"] for r in self._user_rules(patched_loader))
        _run(["money", "rules", "update", "--user", "u1", "--id", str(first),
              "--disable"])

        rc, out, _ = _run([
            "money", "rules", "list", "--user", "u1", "--origin", "user",
            "--enabled-only",
        ])
        assert rc == 0
        assert [r["id"] for r in _json_objects(out)] == [second]

        _run(["money", "rules", "update", "--user", "u1", "--id", str(first),
              "--enable"])
        assert config_store.get_transaction_rule(
            patched_loader.db_path, first,
        )["enabled"] is True

    def test_list_filters_by_source_and_search(self, patched_loader):
        self._add()
        self._add(
            ["--when", "payee:iexact:Hosting Co", "--then", "notes:Hosting"],
            source="monarch-csv",
        )
        rc, out, _ = _run([
            "money", "rules", "list", "--user", "u1", "--source", "monarch-csv",
        ])
        assert rc == 0
        rows = list(_json_objects(out))
        assert [r["conditions"][0]["value"] for r in rows] == ["Hosting Co"]

        rc, out, _ = _run([
            "money", "rules", "list", "--user", "u1", "--search", "github",
        ])
        assert [r["source"] for r in _json_objects(out)] == ["monarch-api"]

    def test_update_of_a_rule_that_is_not_there_is_an_error(self, patched_loader):
        rc, _, err = _run([
            "money", "rules", "update", "--user", "u1",
            "--id", "4242", "--then", "notes:X",
        ])
        assert rc == 2
        assert "4242" in err

    def test_remove_then_remove_again(self, patched_loader):
        self._add()
        rule_id = self._user_rules(patched_loader)[0]["id"]
        rc, out, _ = _run([
            "money", "rules", "remove", "--user", "u1", "--id", str(rule_id),
        ])
        assert rc == 0
        assert f"STATE: removed rule id={rule_id}" in out
        rc, out, _ = _run([
            "money", "rules", "remove", "--user", "u1", "--id", str(rule_id),
        ])
        assert rc == 0
        assert "STATE: noop" in out

    def test_writes_refuse_before_the_migration_has_run(
        self, patched_loader, monkeypatch,
    ):
        monkeypatch.setattr(config_store, "_rules_v2_migrated", lambda conn: False)
        rc, _, err = self._add()
        assert rc == 2
        assert "not migrated" in err

    def test_test_classifies_and_books_for_the_ledger(self, patched_loader):
        self._add()
        rule_id = self._user_rules(patched_loader)[0]["id"]
        rc, out, err = _run([
            "money", "rules", "test", "--user", "u1",
            "--ledger", "personal", "--source", "monarch-api",
            "--description", "GITHUB INC 12345", "--payee", "Github",
            "--amount", "-12.00",
        ])
        assert rc == 0, err
        body = json.loads(out)
        cls = body["classification"]
        assert cls["payee"] == "GitHub"
        assert cls["category_label"] == "Food › Groceries"
        assert cls["tags"] == ["business", "software"]
        assert body["booking"] == {
            "posting": "Expenses:Food:Groceries", "contra": None,
            "contra_source": "import_default",
        }
        assert rule_id in [h["rule_id"] for h in cls["hits"]]
        assert any(
            line["rule_id"] == rule_id and line["outcome"] == "applied"
            for line in body["trace"]
        )

    def test_test_reports_a_ledger_skip_as_no_booking(self, patched_loader):
        self._add(["--when", "tag:iexact:Personal", "--then", "skip:business"],
                  source="")
        rc, out, _ = _run([
            "money", "rules", "test", "--user", "u1",
            "--ledger", "Business", "--source", "monarch-api", "--tag", "Personal",
        ])
        assert rc == 0
        body = json.loads(out)
        assert body["classification"]["skip_ledgers"] == ["business"]
        assert body["booking"] is None

    def test_test_refuses_a_bad_amount_naming_the_flag(self, patched_loader):
        rc, out, err = _run([
            "money", "rules", "test", "--user", "u1",
            "--ledger", "personal", "--source", "monarch-api", "--amount", "12,5",
        ])
        assert rc == 2
        assert "amount" in err
        assert out.strip() == ""

    def test_test_refuses_more_tags_than_the_http_test_does(self, patched_loader):
        """The three `test` surfaces answer one input one way. Refused rather
        than cut, because dropping a tag changes which rules fire."""
        from istota.money.core import rules as rule_engine

        args = []
        for i in range(rule_engine.MAX_PREVIEW_TAGS + 1):
            args += ["--tag", f"t{i}"]
        rc, out, err = _run([
            "money", "rules", "test", "--user", "u1",
            "--ledger", "personal", "--source", "monarch-api", *args,
        ])
        assert rc == 2
        assert str(rule_engine.MAX_PREVIEW_TAGS) in err
        assert out.strip() == ""

    def test_test_needs_an_explicit_ledger_and_source(self, patched_loader):
        """One flag at a time, so each is pinned: argparse's usage line names
        every optional flag too, and could not tell the two apart."""
        for supplied, absent in (
            (["--source", "monarch-api"], "--ledger"),
            (["--ledger", "personal"], "--source"),
        ):
            err = _argparse_refusal([
                "money", "rules", "test", "--user", "u1", "--category", "X", *supplied,
            ])
            assert "the following arguments are required" in err
            assert absent in err.split("the following arguments are required")[1]

    def test_test_refuses_on_a_deployment_the_migration_has_not_reached(
        self, patched_loader, monkeypatch,
    ):
        """Before the v2 migration an import runs the v1 engine, so a v2
        preview would describe behaviour this deployment does not have. The
        HTTP route answers 409; this one refuses rather than printing it."""
        monkeypatch.setattr(config_store, "_rules_v2_migrated", lambda conn: False)
        rc, out, err = _run([
            "money", "rules", "test", "--user", "u1",
            "--ledger", "personal", "--source", "monarch-api", "--category", "Software",
        ])
        assert rc == 2
        assert "not migrated" in err
        assert out.strip() == ""


class TestCategories:
    """``istota money categories`` over the category store."""

    def _by_id(self, ctx, category_id):
        return config_store.get_category(ctx.db_path, category_id)

    def _created_id(self, out: str) -> int:
        return int(out.split("id=")[1].split()[0])

    def test_add_suggests_the_account_from_kind_group_and_name(self, patched_loader):
        rc, out, err = _run([
            "money", "categories", "add", "--user", "u1",
            "--name", "Software", "--group", "Business", "--kind", "expense",
            "--ledger-account", "Business=Expenses:Business:Software",
        ])
        assert rc == 0, err
        assert "STATE: created category id=" in out
        row = self._by_id(patched_loader, self._created_id(out))
        assert row["label"] == "Business › Software"
        assert row["account"] == "Expenses:Business:Software"
        assert row["ledger_accounts"] == {"business": "Expenses:Business:Software"}
        assert row["origin"] == "user"

    def test_a_transfer_needs_an_account(self, patched_loader):
        rc, _, err = _run([
            "money", "categories", "add", "--user", "u1",
            "--name", "Savings", "--kind", "transfer",
        ])
        assert rc == 2
        assert "account" in err

    def test_a_malformed_ledger_account_is_refused(self, patched_loader):
        rc, _, err = _run([
            "money", "categories", "add", "--user", "u1",
            "--name", "Software", "--kind", "expense",
            "--ledger-account", "Expenses:Business:Software",
        ])
        assert rc == 2
        assert "LEDGER=ACCOUNT" in err

    def test_a_duplicate_names_the_existing_id(self, patched_loader):
        existing = next(
            c["id"] for c in config_store.list_categories(patched_loader.db_path)
            if c["label"] == "Food › Groceries"
        )
        rc, _, err = _run([
            "money", "categories", "add", "--user", "u1",
            "--name", "groceries", "--group", "food", "--kind", "expense",
        ])
        assert rc == 2
        assert f"id {existing}" in err

    def test_update_merges_and_edits_ledger_accounts(self, patched_loader):
        _, out, _ = _run([
            "money", "categories", "add", "--user", "u1",
            "--name", "Software", "--group", "Business", "--kind", "expense",
            "--ledger-account", "business=Expenses:Business:Software",
            "--ledger-account", "acme=Expenses:Acme:Software",
        ])
        category_id = self._created_id(out)
        rc, out, err = _run([
            "money", "categories", "update", "--user", "u1", "--id", str(category_id),
            "--account", "Expenses:Software", "--clear-ledger-account", "ACME",
            "--note", "tools",
        ])
        assert rc == 0, err
        assert f"STATE: updated category id={category_id}" in out
        row = self._by_id(patched_loader, category_id)
        assert row["account"] == "Expenses:Software"
        assert row["ledger_accounts"] == {"business": "Expenses:Business:Software"}
        assert (row["name"], row["group_name"], row["note"]) == (
            "Software", "Business", "tools",
        )

    def test_archive_and_unarchive(self, patched_loader):
        groceries = next(
            c["id"] for c in config_store.list_categories(patched_loader.db_path)
            if c["label"] == "Food › Groceries"
        )
        rc, out, _ = _run([
            "money", "categories", "archive", "--user", "u1", "--id", str(groceries),
        ])
        assert rc == 0
        assert f"STATE: archived category id={groceries}" in out
        assert self._by_id(patched_loader, groceries)["archived"] is True

        rc, out, _ = _run([
            "money", "categories", "list", "--user", "u1", "--active-only",
        ])
        assert groceries not in [c["id"] for c in _json_objects(out)]

        rc, out, _ = _run([
            "money", "categories", "archive", "--user", "u1", "--id", str(groceries),
            "--undo",
        ])
        assert rc == 0
        assert self._by_id(patched_loader, groceries)["archived"] is False

    def test_a_missing_category_is_an_error(self, patched_loader):
        for argv in (
            ["update", "--id", "4242", "--note", "x"],
            ["archive", "--id", "4242"],
        ):
            rc, _, err = _run(["money", "categories", argv[0], "--user", "u1", *argv[1:]])
            assert rc == 2
            assert "4242" in err

    def test_list_prints_one_object_per_category(self, patched_loader):
        rc, out, _ = _run(["money", "categories", "list", "--user", "u1"])
        assert rc == 0
        rows = list(_json_objects(out))
        assert len(rows) == len(config_store.list_categories(patched_loader.db_path))
        assert {"id", "label", "kind", "account", "rule_count"} <= set(rows[0])

    def test_delete_refuses_while_a_rule_uses_it(self, patched_loader):
        _, out, _ = _run([
            "money", "categories", "add", "--user", "u1",
            "--name", "Dining", "--group", "Food", "--kind", "expense",
        ])
        category_id = self._created_id(out)
        _run([
            "money", "rules", "add", "--user", "u1", "--source", "",
            "--when", "payee:iexact:Corner Cafe", "--then", "category:Food › Dining",
        ])
        rule_id = config_store.list_transaction_rules(
            patched_loader.db_path, origin="user",
        )[0]["id"]
        rc, _, err = _run([
            "money", "categories", "delete", "--user", "u1", "--id", str(category_id),
        ])
        assert rc == 2
        assert "used by 1 rule" in err and str(rule_id) in err

        config_store.delete_transaction_rule(patched_loader.db_path, rule_id)
        rc, out, _ = _run([
            "money", "categories", "delete", "--user", "u1", "--id", str(category_id),
        ])
        assert rc == 0
        assert f"STATE: removed category id={category_id}" in out
        rc, out, _ = _run([
            "money", "categories", "delete", "--user", "u1", "--id", str(category_id),
        ])
        assert "STATE: noop" in out

    def test_import_accounts_from_a_ledger(self, patched_loader):
        ledger = patched_loader.data_dir / "ledgers" / "personal.beancount"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(
            "2026-01-01 open Expenses:Dining:Lunch USD\n"
            "2026-01-01 open Expenses:Food:Groceries USD\n"
        )
        patched_loader.ledgers = [{"name": "personal", "path": ledger}]
        rc, out, err = _run([
            "money", "categories", "import-accounts", "--user", "u1",
            "--ledger", "Personal",
            "--account", "Expenses:Dining:Lunch", "--account", "Expenses:Food:Groceries",
        ])
        assert rc == 0, err
        assert "STATE: created 1 categories, skipped 1" in out

        rc, _, err = _run([
            "money", "categories", "import-accounts", "--user", "u1",
            "--ledger", "personal", "--account", "Expenses:Never:Opened",
        ])
        assert rc == 2
        assert "not open" in err


class TestRulePreviewAndCoverage:
    """``istota money rules preview|coverage``, the web routes' answers."""

    def _seed(self, ctx):
        from istota.money.db import get_db, init_db, track_monarch_transactions_batch

        init_db(ctx.db_path)
        with get_db(ctx.db_path) as conn:
            track_monarch_transactions_batch(conn, [
                {"id": "a", "amount": -29.99, "merchant": "ACME CLOUD INC",
                 "txn_date": "2026-07-01", "src_category": "Software",
                 "src_source": "monarch-api", "posted_account": "Expenses:Software"},
                {"id": "b", "amount": -12.0, "merchant": "Corner Cafe",
                 "txn_date": "2026-07-04", "src_category": "Restaurants",
                 "src_source": "monarch-api", "posted_account": "Expenses:Food"},
            ], profile="biz")

    def test_preview(self, patched_loader):
        from istota.money.core.transactions import rule_preview

        self._seed(patched_loader)
        rc, out, err = _run([
            "money", "rules", "preview", "--user", "u1", "--source", "",
            "--when", "description:contains:acme",
        ])
        assert rc == 0, err
        body = json.loads(out)
        assert (body["matched"], body["scanned"]) == (1, 2)
        assert body == {"status": "ok", **rule_preview(
            patched_loader.db_path, source="",
            conditions=[{"field": "description", "op": "contains", "value": "acme"}],
        )}

    def test_preview_names_a_bad_clause(self, patched_loader):
        rc, _, err = _run([
            "money", "rules", "preview", "--user", "u1", "--source", "",
            "--when", "amount:eq:Zq7",
        ])
        assert rc == 2
        assert "--when 1:" in err and "Zq7" not in err

    def test_coverage(self, patched_loader):
        from istota.money.core.transactions import rule_coverage

        self._seed(patched_loader)
        rc, out, err = _run([
            "money", "rules", "coverage", "--user", "u1", "--profile", "biz",
        ])
        assert rc == 0, err
        body = json.loads(out)
        assert {v["value"] for v in body["values"]} == {"Software", "Restaurants"}
        assert body == {"status": "ok", **rule_coverage(patched_loader.db_path, profile="biz")}


class TestTags:
    """``istota money tags``."""

    def test_add_list_remove(self, patched_loader):
        rc, out, err = _run([
            "money", "tags", "add", "--user", "u1", "--name", "Travel",
            "--color", "info", "--description", "Trips",
        ])
        assert rc == 0, err
        assert "STATE: created tag name=travel" in out

        rc, out, _ = _run(["money", "tags", "list", "--user", "u1"])
        rows = {r["name"]: r for r in _json_objects(out)}
        assert rows["travel"]["color"] == "info"
        assert rows["travel"]["description"] == "Trips"

        rc, out, _ = _run(["money", "tags", "remove", "--user", "u1", "--name", "TRAVEL"])
        assert rc == 0
        assert "STATE: removed tag name=travel" in out
        rc, out, _ = _run(["money", "tags", "remove", "--user", "u1", "--name", "travel"])
        assert rc == 0
        assert "STATE: noop" in out

    def test_a_bad_name_is_refused(self, patched_loader):
        rc, _, err = _run(["money", "tags", "add", "--user", "u1", "--name", "two words"])
        assert rc == 2
        assert "letters, digits" in err

    def test_a_tag_a_rule_adds_cannot_be_removed(self, patched_loader):
        _run([
            "money", "rules", "add", "--user", "u1", "--source", "",
            "--when", "description:contains:GITHUB", "--then", "tags:travel",
        ])
        rule_id = config_store.list_transaction_rules(
            patched_loader.db_path, origin="user",
        )[0]["id"]
        rc, _, err = _run(["money", "tags", "remove", "--user", "u1", "--name", "travel"])
        assert rc == 2
        assert "used by 1 rule" in err
        assert str(rule_id) in err
        assert "travel" in {t["name"] for t in config_store.list_tags(patched_loader.db_path)}

    def test_update_and_archive(self, patched_loader):
        _run(["money", "tags", "add", "--user", "u1", "--name", "travel", "--color", "info"])
        rc, out, err = _run([
            "money", "tags", "update", "--user", "u1", "--name", "Travel",
            "--description", "Trips",
        ])
        assert rc == 0, err
        assert "STATE: updated tag name=travel" in out
        tag = {t["name"]: t for t in config_store.list_tags(patched_loader.db_path)}["travel"]
        assert (tag["color"], tag["description"]) == ("info", "Trips")

        rc, out, _ = _run(["money", "tags", "archive", "--user", "u1", "--name", "travel"])
        assert rc == 0
        assert "STATE: archived tag name=travel" in out
        rc, out, _ = _run([
            "money", "tags", "archive", "--user", "u1", "--name", "travel", "--undo",
        ])
        assert "STATE: unarchived tag name=travel" in out

        rc, _, err = _run(["money", "tags", "archive", "--user", "u1", "--name", "nowhere"])
        assert rc == 2
        assert "nowhere" in err

        rc, _, err = _run(["money", "tags", "update", "--user", "u1", "--name", "travel"])
        assert rc == 2
        assert "at least one field" in err

    def test_a_rename_carries_the_rule_that_adds_the_tag(self, patched_loader):
        _run([
            "money", "rules", "add", "--user", "u1", "--source", "",
            "--when", "description:contains:GITHUB", "--then", "tags:travel",
        ])
        rc, out, err = _run([
            "money", "tags", "update", "--user", "u1", "--name", "travel", "--rename", "trips",
        ])
        assert rc == 0, err
        assert "STATE: updated tag name=trips" in out
        rule = config_store.list_transaction_rules(patched_loader.db_path, origin="user")[0]
        assert {"type": "tags", "add": ["trips"]} in rule["actions"]

    def test_a_rename_rewrites_a_hand_typed_entry_and_says_so(self, patched_loader):
        """ISSUE-1294: no stored row carries it, so only the text pass reaches it."""
        config_store.create_tag(patched_loader.db_path, name="travel")
        path = patched_loader.data_dir / "ledgers" / "household.beancount"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            'option "operating_currency" "USD"\n'
            "2020-01-01 open Assets:Cash\n2020-01-01 open Expenses:Travel\n"
            '2026-11-02 * "Rail Co" "Fare" #travel\n  id: "hand-1"\n  edited: "2026-12-12"\n'
            "  Expenses:Travel  12.00 USD\n  Assets:Cash\n"
        )
        patched_loader.ledgers.append({"name": "household", "path": path})

        rc, out, err = _run([
            "money", "tags", "update", "--user", "u1", "--name", "travel", "--rename", "trips",
        ])

        assert rc == 0, err
        assert '"in_place": 1' in out
        text = path.read_text()
        assert '"Fare" #trips\n' in text
        assert 'edited: "2026-12-12"' in text

    def test_a_refusal_naming_only_a_ledger_route_lists_no_empty_ids(self, patched_loader):
        exc = config_store.InUseError([], ["business"])
        err = io.StringIO()
        with redirect_stderr(err):
            assert cli_money._print_in_use(exc) == 2
        assert "ledger route" in err.getvalue()
        assert "(ids" not in err.getvalue()


class TestLedgers:
    """``istota money ledgers``."""

    @pytest.fixture
    def ledger_ctx(self, patched_loader):
        folder = patched_loader.data_dir / "ledgers"
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("household", "studio"):
            path = folder / f"{name}.beancount"
            path.write_text('option "operating_currency" "USD"\n')
            patched_loader.ledgers.append({"name": name, "path": path})
        return patched_loader

    def test_list_add_order_archive_unarchive(self, ledger_ctx):
        rc, out, err = _run(["money", "ledgers", "list", "--user", "u1"])
        assert rc == 0, err
        rows = list(_json_objects(out))
        assert [(r["name"], r["default"], r["takes"]) for r in rows] == [
            ("household", True, "all"), ("studio", False, "none"),
        ]

        rc, out, err = _run([
            "money", "ledgers", "add", "--user", "u1", "--name", "Aside",
            "--title", "Aside", "--currency", "EUR", "--starter",
        ])
        assert rc == 0, err
        assert "STATE: created ledger name=aside" in out
        aside = ledger_ctx.data_dir / "ledgers" / "aside.beancount"
        assert "Equity:Opening-Balances" in aside.read_text()
        ledger_ctx.ledgers.append({"name": "aside", "path": aside})

        rc, out, err = _run([
            "money", "ledgers", "order", "--user", "u1", "studio", "aside", "household",
        ])
        assert rc == 0, err
        assert "STATE: updated ledger order=studio,aside,household" in out

        rc, out, err = _run(["money", "ledgers", "archive", "--user", "u1", "--name", "aside"])
        assert rc == 0, err
        assert "STATE: archived ledger name=aside" in out
        assert config_store.archived_ledgers(ledger_ctx.db_path) == {"aside"}
        rc, out, _ = _run(["money", "ledgers", "list", "--user", "u1"])
        assert [r["name"] for r in _json_objects(out)] == ["studio", "household", "aside"]

        rc, out, err = _run(["money", "ledgers", "unarchive", "--user", "u1", "--name", "aside"])
        assert rc == 0, err
        assert "STATE: unarchived ledger name=aside" in out
        assert config_store.archived_ledgers(ledger_ctx.db_path) == set()

    def test_a_refused_archive_names_its_references(self, ledger_ctx):
        import sqlite3

        with sqlite3.connect(ledger_ctx.db_path) as conn:
            conn.execute("INSERT INTO monarch_profiles(name, ledger) VALUES ('biz', 'studio')")
        rc, _, err = _run(["money", "ledgers", "archive", "--user", "u1", "--name", "studio"])
        assert rc == 2
        assert "biz" in err
        assert config_store.archived_ledgers(ledger_ctx.db_path) == set()

    def test_refusals(self, ledger_ctx):
        rc, _, err = _run(["money", "ledgers", "add", "--user", "u1", "--name", "Studio"])
        assert rc == 2 and "exists" in err
        rc, _, err = _run(["money", "ledgers", "order", "--user", "u1", "studio"])
        assert rc == 2 and "household" in err
        rc, _, err = _run(["money", "ledgers", "archive", "--user", "u1", "--name", "nosuch"])
        assert rc == 2 and "nosuch" in err


@pytest.fixture
def detection_ctx(patched_loader, tmp_path):
    ledger = tmp_path / "business.beancount"
    ledger.write_text('2024-01-01 open Income:Consulting USD\n')
    patched_loader.ledgers = [{"name": "Business", "path": ledger}]
    config_store.upsert_company(patched_loader.db_path, "acme", name="Acme",
                              bank_account="Assets:Bank:Checking")
    return patched_loader


def test_company_detection_ensure_update_and_disable(detection_ctx):
    args = ["money", "company", "ensure", "--user", "alice", "--key", "acme",
            "--payment-detection-enabled", "--payment-detection-ledger", "business",
            "--payment-detection-income-account", "Income:Consulting"]
    for state in ("updated", "noop"):
        rc, out, err = _run(args)
        assert rc == 0, err
        assert f"STATE: {state}" in out
    rc, _, err = _run(["money", "company", "update", "--user", "alice", "--key", "acme",
                       "--address", "1 Main St"])
    assert rc == 0, err
    saved = config_store.load_invoicing(detection_ctx.db_path).companies["acme"]
    assert saved.payment_detection_enabled is True
    assert saved.payment_detection_ledger == "Business"
    assert saved.bank_account == "Assets:Bank:Checking"
    detection_ctx.ledgers = []
    rc, _, err = _run(["money", "company", "update", "--user", "alice", "--key", "acme",
                       "--no-payment-detection-enabled"])
    assert rc == 0, err
    saved = config_store.load_invoicing(detection_ctx.db_path).companies["acme"]
    assert saved.payment_detection_enabled is False
    assert saved.payment_detection_income_account == "Income:Consulting"


@pytest.mark.parametrize("replace", [False, True])
def test_detection_config_import_export_and_diff(detection_ctx, tmp_path, replace):
    import tomli
    path = tmp_path / "invoicing.toml"
    path.write_text('[companies.acme]\npayment_detection_enabled = true\n'
                    'payment_detection_ledger = "business"\n'
                    'payment_detection_income_account = "Income:Consulting"\n')
    args = ["money", "config", "import", "--user", "alice", "--file", str(path), "--strict"]
    if replace:
        args.append("--replace")
    rc, out, err = _run(args + ["--dry-run"])
    assert rc == 0, err
    assert "STATE: updated company key=acme" in out
    assert not config_store.load_invoicing(detection_ctx.db_path).companies["acme"].payment_detection_enabled
    rc, _, err = _run(args)
    assert rc == 0, err
    rc, out, err = _run(["money", "config", "export", "--user", "alice", "--section", "invoicing"])
    assert rc == 0, err
    exported = tomli.loads(out)
    assert exported["companies"]["acme"]["payment_detection_ledger"] == "Business"
    assert exported["companies"]["acme"]["payment_detection_enabled"] is True
    path.write_text(out)
    rc, out, err = _run(args)
    assert rc == 0, err
    assert "STATE: noop company key=acme" in out
    path.write_text('[companies.acme]\npayment_detection_enabled = false\n')
    detection_ctx.ledgers = []
    rc, out, err = _run(["money", "config", "diff", "--user", "alice", "--file", str(path)])
    assert rc == 0, err
    assert "STATE: updated company key=acme" in out
    rc, _, err = _run(["money", "config", "import", "--user", "alice", "--file", str(path)])
    assert rc == 0, err
    saved = config_store.load_invoicing(detection_ctx.db_path).companies["acme"]
    assert saved.payment_detection_enabled is False
    assert saved.payment_detection_ledger == "Business"
    assert saved.payment_detection_income_account == "Income:Consulting"
    rc, exported, err = _run(["money", "config", "export", "--user", "alice", "--section", "invoicing"])
    assert rc == 0, err
    assert tomli.loads(exported)["companies"]["acme"]["payment_detection_enabled"] is False
    path.write_text('[companies.acme]\nname = "Renamed"\n')
    assert _run(["money", "config", "import", "--user", "alice", "--file", str(path)])[0] == 0
    assert config_store.load_invoicing(detection_ctx.db_path).companies["acme"].payment_detection_ledger == "Business"


@pytest.mark.parametrize("field,value", [
    ("payment_detection_enabled", '"yes"'),
    ("payment_detection_ledger", '"another-users-ledger"'),
    ("payment_detection_income_account", '"Income:Unknown"'),
    ("payment_detection_income_account", '"Assets:Bank:Checking"'),
])
@pytest.mark.parametrize("mode", [[], ["--dry-run"], ["--replace"]])
def test_detection_import_rejects_invalid_without_writes(detection_ctx, tmp_path, field, value, mode):
    values = {"payment_detection_enabled": "true", "payment_detection_ledger": '"Business"',
              "payment_detection_income_account": '"Income:Consulting"'}
    values[field] = value
    path = tmp_path / "invalid.toml"
    path.write_text('next_invoice_number = 99\n[companies.acme]\n' +
                    "\n".join(f"{k} = {v}" for k, v in values.items()))
    rc, _, err = _run(["money", "config", "import", "--user", "alice", "--file", str(path), *mode])
    assert rc == 2
    assert "payment" in err.lower()
    saved = config_store.load_invoicing(detection_ctx.db_path)
    assert saved.next_invoice_number == 1
    assert saved.companies["acme"].payment_detection_enabled is False


@pytest.mark.parametrize("flag,value", [
    ("--payment-detection-ledger", "another-users-ledger"),
    ("--payment-detection-income-account", "Income:Unknown"),
])
def test_company_detection_rejects_invalid_selection(detection_ctx, flag, value):
    rc, _, err = _run([
        "money", "company", "update", "--user", "alice", "--key", "acme",
        "--payment-detection-enabled", "--payment-detection-ledger", "Business",
        "--payment-detection-income-account", "Income:Consulting", flag, value,
    ])
    assert rc == 2
    assert "payment" in err.lower()
    assert not config_store.load_invoicing(detection_ctx.db_path).companies["acme"].payment_detection_enabled


def test_merge_import_preserves_omitted_enabled_detection(detection_ctx, tmp_path):
    config_store.upsert_company(detection_ctx.db_path, "acme", payment_detection_enabled=True,
                               payment_detection_ledger="Business",
                               payment_detection_income_account="Income:Consulting")
    path = tmp_path / "partial.toml"
    path.write_text('[companies.acme]\nname = "Renamed"\n')
    rc, _, err = _run(["money", "config", "import", "--user", "alice", "--file", str(path)])
    assert rc == 0, err
    saved = config_store.load_invoicing(detection_ctx.db_path).companies["acme"]
    assert saved.payment_detection_enabled is True
    assert saved.payment_detection_ledger == "Business"
    assert saved.payment_detection_income_account == "Income:Consulting"
    assert saved.name == "Renamed"


@pytest.mark.parametrize("kind,pattern", [
    ("se_income", "Income:Consulting"), ("se_expense", "Expenses:Business"),
])
def test_tax_pattern_remove_last_is_refused(patched_loader, kind, pattern):
    config_store.add_tax_pattern(patched_loader.db_path, kind, pattern)
    rc, _, err = _run([
        "money", "tax", "pattern", "remove", "--user", "u1",
        "--kind", kind, "--pattern", pattern,
    ])
    assert rc == 2
    assert "last" in err
    assert config_store.list_tax_patterns(patched_loader.db_path)[kind] == [pattern]


def test_tax_pattern_remove_takes_out_a_stored_bad_pattern(patched_loader):
    db_path = patched_loader.db_path
    config_store.save_tax(db_path, TaxConfig(tax_year=2026, se_income_accounts=["Income:X", "["]))
    rc, _, _ = _run([
        "money", "tax", "pattern", "remove", "--user", "u1",
        "--kind", "se_income", "--pattern", "[",
    ])
    assert rc == 0
    assert config_store.list_tax_patterns(db_path)["se_income"] == ["Income:X"]


@pytest.mark.parametrize("extra", [[], ["--replace"]])
@pytest.mark.parametrize("bad", ["[", " Income:X", ""])
def test_tax_import_refuses_a_bad_pattern(patched_loader, tmp_path, extra, bad):
    toml_path = tmp_path / "in.toml"
    toml_path.write_text(
        f'''[tax.accounts]\nse_income = ["Income:X", "{bad}"]\nse_expenses = ["Expenses:Y"]\n'''
    )
    rc, _, err = _run([
        "money", "config", "import", "--user", "u1",
        "--file", str(toml_path), "--section", "tax", *extra,
    ])
    assert rc != 0
    assert "se_income" in err
    assert config_store.list_tax_patterns(patched_loader.db_path)["se_income"] == []


class TestTaxPriorYearAgi:
    """`tax set` and the importer carry the prior-year AGI (#1044)."""

    def test_set_and_clear(self, patched_loader):
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1", "--prior-year-agi", "0",
        ])
        assert rc == 0 and "STATE: updated" in out
        assert config_store.load_tax(patched_loader.db_path).prior_year_agi == 0
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1", "--clear-prior-year-agi",
        ])
        assert rc == 0 and "STATE: updated" in out
        assert config_store.load_tax(patched_loader.db_path).prior_year_agi is None

    def test_set_and_clear_together_is_refused(self, patched_loader):
        assert "not allowed with" in _argparse_refusal([
            "money", "tax", "set", "--user", "u1",
            "--prior-year-agi", "1", "--clear-prior-year-agi",
        ])

    @pytest.mark.parametrize("flag, name", [
        ("--prior-year-agi", "prior_year_agi"),
        ("--w2-income", "you.wages"),
        ("--spouse-w2-income", "spouse.wages"),
        ("--spouse-se-income-ytd", "spouse.se_income_ytd"),
    ])
    @pytest.mark.parametrize("bad", ["inf", "nan"])
    def test_a_non_finite_amount_is_refused(self, patched_loader, flag, name, bad):
        rc, _, err = _run(["money", "tax", "set", "--user", "u1", flag, bad])
        assert rc != 0
        assert name in err
        cfg = config_store.load_tax(patched_loader.db_path)
        assert cfg.prior_year_agi is None
        assert cfg.you == EarnerInputs() and cfg.spouse == EarnerInputs()

    @pytest.mark.parametrize("extra", [[], ["--replace"]])
    def test_import_carries_it(self, patched_loader, tmp_path, extra):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text("[tax.safe_harbor]\nprior_year_agi = 210000\n")
        rc, _, _ = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "tax", *extra,
        ])
        assert rc == 0
        assert config_store.load_tax(patched_loader.db_path).prior_year_agi == 210_000

    @pytest.mark.parametrize("extra", [[], ["--replace"]])
    def test_import_refuses_a_non_finite_amount(self, patched_loader, tmp_path, extra):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text("[tax.safe_harbor]\nprior_year_agi = inf\n")
        rc, _, err = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "tax", *extra,
        ])
        assert rc != 0
        assert "prior_year_agi" in err
        assert config_store.load_tax(patched_loader.db_path).prior_year_agi is None


class TestTaxPriorYearStateAgi:
    """`tax set` and the importer carry the prior-year state AGI."""

    def _stored(self, patched_loader):
        return config_store.load_tax(patched_loader.db_path).prior_year_state_agi

    def test_set_and_clear(self, patched_loader):
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1",
            "--prior-year-agi", "200000", "--prior-year-state-agi", "-500",
        ])
        assert rc == 0 and "STATE: updated" in out
        assert self._stored(patched_loader) == -500
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1", "--clear-prior-year-state-agi",
        ])
        assert rc == 0 and "STATE: updated" in out
        assert self._stored(patched_loader) is None
        assert config_store.load_tax(patched_loader.db_path).prior_year_agi == 200_000

    def test_setting_the_same_value_is_a_noop(self, patched_loader):
        argv = ["money", "tax", "set", "--user", "u1", "--prior-year-state-agi", "0"]
        assert _run(argv)[0] == 0
        rc, out, _ = _run(argv)
        assert rc == 0 and "STATE: noop" in out

    def test_set_and_clear_together_is_refused(self, patched_loader):
        assert "not allowed with" in _argparse_refusal([
            "money", "tax", "set", "--user", "u1",
            "--prior-year-state-agi", "1", "--clear-prior-year-state-agi",
        ])

    @pytest.mark.parametrize("bad", ["inf", "nan"])
    def test_a_non_finite_value_is_refused(self, patched_loader, bad):
        rc, _, err = _run([
            "money", "tax", "set", "--user", "u1", "--prior-year-state-agi", bad,
        ])
        assert rc != 0
        assert "prior_year_state_agi" in err
        assert self._stored(patched_loader) is None

    @pytest.mark.parametrize("extra", [[], ["--replace"]])
    def test_import_carries_it(self, patched_loader, tmp_path, extra):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text("[tax.safe_harbor]\nprior_year_state_agi = 160000\n")
        rc, _, _ = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "tax", *extra,
        ])
        assert rc == 0
        assert self._stored(patched_loader) == 160_000

    @pytest.mark.parametrize("extra", [[], ["--replace"]])
    def test_import_refuses_a_non_finite_value(self, patched_loader, tmp_path, extra):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text("[tax.safe_harbor]\nprior_year_state_agi = nan\n")
        rc, _, err = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "tax", *extra,
        ])
        assert rc != 0
        assert "prior_year_state_agi" in err
        assert self._stored(patched_loader) is None


_YOURS = EarnerInputs(
    wages=90_000, ss_wages=85_000, federal_withholding=12_000,
    state_withholding=4_000, w2_months=6,
)
_SPOUSES = EarnerInputs(
    wages=60_000, ss_wages=0, federal_withholding=7_000,
    state_withholding=3_000, w2_months=9, se_income_ytd=-2_000,
)


def _seed_earners(db_path) -> None:
    config_store.update_tax_inputs(
        db_path,
        you=config_store.earner_inputs_dict(_YOURS, "you"),
        spouse=config_store.earner_inputs_dict(_SPOUSES, "spouse"),
    )


def _import_tax(toml_path, *extra) -> tuple[int, str, str]:
    return _run([
        "money", "config", "import", "--user", "u1",
        "--file", str(toml_path), "--section", "tax", *extra,
    ])


class TestTaxSetEarners:
    """`tax set` takes each spouse's W-2, and the spouse's own SE income."""

    def test_sets_both_earners(self, patched_loader):
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1",
            "--w2-income", "90000", "--w2-ss-wages", "85000",
            "--w2-federal-withholding", "12000", "--w2-state-withholding", "4000",
            "--w2-months", "6",
            "--spouse-w2-income", "60000", "--spouse-w2-ss-wages", "0",
            "--spouse-w2-federal-withholding", "7000",
            "--spouse-w2-state-withholding", "3000", "--spouse-w2-months", "9",
            "--spouse-se-income-ytd", "-2000",
        ])
        assert rc == 0 and "STATE: updated" in out
        cfg = config_store.load_tax(patched_loader.db_path)
        assert cfg.you == _YOURS
        assert cfg.spouse == _SPOUSES

    def test_an_absent_flag_leaves_the_field_alone(self, patched_loader):
        _seed_earners(patched_loader.db_path)
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1", "--spouse-w2-income", "70000",
        ])
        assert rc == 0 and "STATE: updated" in out
        cfg = config_store.load_tax(patched_loader.db_path)
        assert cfg.you == _YOURS
        assert cfg.spouse.wages == 70_000
        assert cfg.spouse.se_income_ytd == -2_000

    def test_clear_ss_wages_means_same_as_wages(self, patched_loader):
        _seed_earners(patched_loader.db_path)
        rc, out, _ = _run([
            "money", "tax", "set", "--user", "u1",
            "--clear-w2-ss-wages", "--clear-spouse-w2-ss-wages",
        ])
        assert rc == 0 and "STATE: updated" in out
        cfg = config_store.load_tax(patched_loader.db_path)
        assert cfg.you.ss_wages is None and cfg.spouse.ss_wages is None
        assert cfg.spouse.wages == 60_000

    def test_ss_wages_and_its_clear_together_are_refused(self, patched_loader):
        assert "not allowed with" in _argparse_refusal([
            "money", "tax", "set", "--user", "u1",
            "--spouse-w2-ss-wages", "1", "--clear-spouse-w2-ss-wages",
        ])

    @pytest.mark.parametrize("flag, value, name", [
        ("--w2-months", "13", "you.w2_months"),
        ("--spouse-w2-months", "0", "spouse.w2_months"),
        ("--w2-ss-wages", "-1", "you.ss_wages"),
    ])
    def test_refuses_an_out_of_range_value(self, patched_loader, flag, value, name):
        rc, _, err = _run(["money", "tax", "set", "--user", "u1", flag, value])
        assert rc != 0
        assert name in err
        cfg = config_store.load_tax(patched_loader.db_path)
        assert cfg.you == EarnerInputs() and cfg.spouse == EarnerInputs()

    def test_there_is_no_flag_for_your_se_income(self, patched_loader):
        # Yours is the ledger's.
        assert "unrecognized arguments" in _argparse_refusal([
            "money", "tax", "set", "--user", "u1", "--se-income-ytd", "1",
        ])


class TestTaxTomlEarners:
    """`[tax.w2]` is yours; `[tax.spouse.w2]` and `[tax.spouse.se]` the spouse's."""

    def test_export_then_import_round_trips_both_earners(
        self, patched_loader, tmp_path,
    ):
        _seed_earners(patched_loader.db_path)
        export_path = tmp_path / "tax.toml"
        rc, _, _ = _run([
            "money", "config", "export", "--user", "u1",
            "--section", "tax", "--file", str(export_path),
        ])
        assert rc == 0
        exported = tomli.loads(export_path.read_text())["tax"]
        assert exported["w2"] == {
            "income": 90_000, "ss_wages": 85_000, "federal_withholding": 12_000,
            "state_withholding": 4_000, "months": 6,
        }
        assert exported["spouse"] == {
            "w2": {
                "income": 60_000, "ss_wages": 0, "federal_withholding": 7_000,
                "state_withholding": 3_000, "months": 9,
            },
            "se": {"income_ytd": -2_000},
        }

        other = tmp_path / "other" / "money.db"
        other.parent.mkdir()
        config_store.init_db(other)
        other_ctx = UserContext(data_dir=other.parent, ledgers=[], db_path=other)
        with patch.object(cli_money, "_load_user_ctx", return_value=other_ctx):
            rc, _, err = _import_tax(export_path, "--strict")
        assert rc == 0, err
        cfg = config_store.load_tax(other)
        assert cfg.you == _YOURS
        assert cfg.spouse == _SPOUSES

    def test_defaults_are_not_exported(self, patched_loader):
        config_store.update_tax_inputs(
            patched_loader.db_path, you={"wages": 50_000}, spouse={"w2_months": 12},
        )
        tax = cli_money._section_to_dict(patched_loader, "tax")["tax"]
        assert tax["w2"] == {"income": 50_000}
        assert "spouse" not in tax

    @pytest.mark.parametrize("toml, key", [
        ('[tax.spouse]\nname = "x"\n', "tax.spouse.name"),
        ("[tax.spouse.w2]\nsalary = 1\n", "tax.spouse.w2.salary"),
        ("[tax.spouse.se]\nincome = 1\n", "tax.spouse.se.income"),
        ("[tax.w2]\nse_income_ytd = 1\n", "tax.w2.se_income_ytd"),
        ("[tax.se]\nincome_ytd = 1\n", "tax.se"),
    ])
    def test_strict_refuses_an_unknown_key(self, patched_loader, tmp_path, toml, key):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text(toml)
        rc, _, err = _import_tax(toml_path, "--strict")
        assert rc == 2
        assert key in err
        cfg = config_store.load_tax(patched_loader.db_path)
        assert cfg.you == EarnerInputs() and cfg.spouse == EarnerInputs()

    def test_merge_keeps_what_the_file_omits(self, patched_loader, tmp_path):
        _seed_earners(patched_loader.db_path)
        toml_path = tmp_path / "in.toml"
        toml_path.write_text(
            "[tax.w2]\nmonths = 8\n[tax.spouse.w2]\nincome = 70000\n",
        )
        rc, _, err = _import_tax(toml_path)
        assert rc == 0, err
        cfg = config_store.load_tax(patched_loader.db_path)
        assert cfg.you == EarnerInputs(**{**vars(_YOURS), "w2_months": 8})
        assert cfg.spouse == EarnerInputs(**{**vars(_SPOUSES), "wages": 70_000})

    def test_merge_of_a_file_without_earners_keeps_them(self, patched_loader, tmp_path):
        _seed_earners(patched_loader.db_path)
        toml_path = tmp_path / "in.toml"
        toml_path.write_text("[tax]\ntax_year = 2027\n")
        assert _import_tax(toml_path)[0] == 0
        cfg = config_store.load_tax(patched_loader.db_path)
        assert cfg.you == _YOURS and cfg.spouse == _SPOUSES

    @pytest.mark.parametrize("extra", [[], ["--replace"]])
    @pytest.mark.parametrize("toml, name", [
        ("[tax.spouse.w2]\nmonths = 13\n", "spouse.w2_months"),
        ("[tax.w2]\nss_wages = -1\n", "you.ss_wages"),
        ("[tax.spouse.se]\nincome_ytd = nan\n", "spouse.se_income_ytd"),
        ('[tax.spouse.w2]\nincome = "lots"\n', "spouse.wages"),
    ])
    def test_import_refuses_a_bad_value(self, patched_loader, tmp_path, extra, toml, name):
        toml_path = tmp_path / "in.toml"
        toml_path.write_text(toml)
        rc, _, err = _import_tax(toml_path, *extra)
        assert rc != 0
        assert name in err
        cfg = config_store.load_tax(patched_loader.db_path)
        assert cfg.you == EarnerInputs() and cfg.spouse == EarnerInputs()


# ISSUE-1055: the import path stored a filing status, state or year that the
# web route and `tax set` refuse, and `tax set` itself took any year.
@pytest.mark.parametrize("extra", [[], ["--replace"]])
@pytest.mark.parametrize("line,word", [
    ('filing_status = "MFJ"', "filing status"),
    ('filing_status = "married"', "filing status"),
    ('state = "ZZ"', "state"),
    ("tax_year = 0", "tax_year"),
    ('tax_year = "2026"', "tax_year"),
])
def test_tax_import_refuses_a_bad_scalar(patched_loader, tmp_path, extra, line, word):
    db_path = patched_loader.db_path
    config_store.save_tax(db_path, TaxConfig(tax_year=2026, filing_status="single", state=""))
    toml_path = tmp_path / "in.toml"
    toml_path.write_text(f"[tax]\n{line}\n")

    rc, _, err = _run([
        "money", "config", "import", "--user", "u1",
        "--file", str(toml_path), "--section", "tax", *extra,
    ])

    assert rc != 0
    assert word in err
    stored = config_store.load_tax(db_path)
    assert (stored.filing_status, stored.tax_year, stored.state) == ("single", 2026, "")


def test_tax_import_takes_a_good_status_and_normalizes_the_state(patched_loader, tmp_path):
    toml_path = tmp_path / "in.toml"
    toml_path.write_text('[tax]\nfiling_status = "single"\nstate = " ca "\ntax_year = 2025\n')

    rc, _, err = _run([
        "money", "config", "import", "--user", "u1",
        "--file", str(toml_path), "--section", "tax",
    ])

    assert rc == 0, err
    stored = config_store.load_tax(patched_loader.db_path)
    assert (stored.filing_status, stored.tax_year, stored.state) == ("single", 2025, "CA")


def test_tax_set_refuses_a_year_out_of_range(patched_loader):
    db_path = patched_loader.db_path
    config_store.save_tax(db_path, TaxConfig(tax_year=2026))

    rc, _, err = _run(["money", "tax", "set", "--user", "u1", "--tax-year", "0"])

    assert rc != 0
    assert "tax_year" in err
    assert config_store.load_tax(db_path).tax_year == 2026


# =============================================================================
# import-file, review, import-accounts, ledger-routes
# =============================================================================

_FULLVIEW = "fidelity-fullview-csv"
_EVERYDAY = "Everyday Card (Example Bank)"


@pytest.fixture
def import_ctx(patched_loader):
    """Two real ledgers beside the database: household takes everything."""
    from istota.money.db import init_db

    # `resolve_for_user` runs this through `ensure_initialised`; the patched
    # loader does not.
    init_db(patched_loader.db_path)
    folder = patched_loader.data_dir / "ledgers"
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("household", "studio"):
        path = folder / f"{name}.beancount"
        path.write_text(f'option "title" "{name}"\noption "operating_currency" "USD"\n')
        patched_loader.ledgers.append({"name": name, "path": path})
    return patched_loader


def _export(tmp_path):
    from .fullview_export import Row, write_fullview_csv

    return write_fullview_csv(tmp_path / "Transactions.csv", [
        Row("Unlisted Vendor", "Dec-04-2026", "Uncharted", "Nothing Known", "EXPENSE",
            _EVERYDAY, "-7.00"),
    ])


def _stored_rows(db_path):
    from istota.money.db import get_db

    with get_db(db_path) as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT id, review_flags_json FROM money_transactions"
        ).fetchall()]


def _batch_count(db_path):
    from istota.money.db import get_db

    with get_db(db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM money_import_batches").fetchone()[0]


class TestImportFile:
    def test_without_yes_it_previews_and_stores_nothing(self, import_ctx, tmp_path):
        rc, out, err = _run(["money", "import-file", "--user", "u1", str(_export(tmp_path))])
        assert rc == 0, err
        preview = next(_json_objects(out.split("STATE:")[0]))
        assert preview["counts"]["unmapped"] == 1
        assert preview["unmapped_accounts"][0]["source_account"] == _EVERYDAY
        assert "re-run with --yes" in out
        assert _stored_rows(import_ctx.db_path) == []
        assert _batch_count(import_ctx.db_path) == 0

    def test_yes_with_map_imports_and_books(self, import_ctx, tmp_path):
        rc, out, err = _run([
            "money", "import-file", "--user", "u1", str(_export(tmp_path)),
            "--map", f"{_EVERYDAY}=Liabilities:Example:Everyday", "--yes",
        ])
        assert rc == 0, err
        assert "STATE: created import batch=" in out
        assert "inserted=1" in out
        text = (import_ctx.data_dir / "ledgers" / "household.beancount").read_text()
        assert "Liabilities:Example:Everyday" in text
        accounts = config_store.list_import_accounts(import_ctx.db_path)
        assert accounts[0]["ledgers"] == {"household": "Liabilities:Example:Everyday"}

    def test_a_standard_csv_imports(self, import_ctx, tmp_path):
        statement = tmp_path / "statement.csv"
        statement.write_text(
            "date,amount,description,account\n"
            "2026-12-04,-7.00,EXAMPLE VENDOR 0042,Example Card 4821\n",
            encoding="utf-8",
        )
        rc, out, err = _run([
            "money", "import-file", "--user", "u1", str(statement),
            "--map", "Example Card 4821=Liabilities:Example:Card", "--yes",
        ])
        assert rc == 0, err
        assert "inserted=1" in out
        accounts = config_store.list_import_accounts(import_ctx.db_path)
        assert [(a["source"], a["source_account"]) for a in accounts] == [
            ("standard-csv", "Example Card 4821"),
        ]

    def test_yes_with_an_account_unmapped_refuses_and_keeps_nothing(self, import_ctx, tmp_path):
        rc, _, err = _run([
            "money", "import-file", "--user", "u1", str(_export(tmp_path)), "--yes",
        ])
        assert rc == 2
        assert _EVERYDAY in err
        assert "--map" in err
        assert _stored_rows(import_ctx.db_path) == []
        assert _batch_count(import_ctx.db_path) == 0

    def test_a_file_that_needs_the_model_is_refused(self, import_ctx, tmp_path):
        bogus = tmp_path / "bogus.csv"
        bogus.write_text("a,b\n1,2\n")
        rc, _, err = _run(["money", "import-file", "--user", "u1", str(bogus), "--yes"])
        assert rc == 2
        assert "needs the model" in err
        assert "standard CSV (columns date, amount, description, account;" in err
        assert _batch_count(import_ctx.db_path) == 0

    def test_an_ofx_statement_imports_with_an_account(self, import_ctx, tmp_path):
        from . import statement_files as sf

        statement = tmp_path / "statement.qfx"
        statement.write_text(sf.ofx_sgml())
        rc, _, err = _run(["money", "import-file", "--user", "u1", str(statement)])
        assert rc == 2
        assert "--account" in err
        assert "Example Bank …4821" in err

        rc, out, err = _run([
            "money", "import-file", "--user", "u1", str(statement),
            "--account", "Example Card 4821",
            "--map", "Example Card 4821=Liabilities:Example:Card", "--yes",
        ])
        assert rc == 0, err
        preview = next(_json_objects(out.split("STATE:")[0]))
        assert preview["conversion"]["method"] == "ofx"
        assert preview["conversion_checks"]["rows"] == 5
        assert "inserted=5" in out
        accounts = config_store.list_import_accounts(import_ctx.db_path)
        assert [(a["source"], a["source_account"]) for a in accounts] == [
            ("standard-csv", "Example Card 4821"),
        ]

    def test_a_preview_while_another_import_runs_discards_its_batch(self, import_ctx, tmp_path):
        from istota.money import intake_ops

        with intake_ops.import_lock(import_ctx.db_path):
            rc, out, err = _run(["money", "import-file", "--user", "u1", str(_export(tmp_path))])
        assert rc == 0, err
        assert "re-run with --yes" in out
        assert _batch_count(import_ctx.db_path) == 0

    def test_an_import_while_another_runs_is_a_clean_refusal(self, import_ctx, tmp_path):
        from istota.money import intake_ops

        with intake_ops.import_lock(import_ctx.db_path):
            rc, _, err = _run([
                "money", "import-file", "--user", "u1", str(_export(tmp_path)),
                "--map", f"{_EVERYDAY}=Liabilities:Example:Everyday", "--yes",
            ])
        assert rc == 2
        assert "another import is running" in err
        assert "Traceback" not in err
        assert _stored_rows(import_ctx.db_path) == []
        assert _batch_count(import_ctx.db_path) == 0


class TestReviewVerbs:
    def test_list_then_accept(self, import_ctx, tmp_path):
        _run([
            "money", "import-file", "--user", "u1", str(_export(tmp_path)),
            "--map", f"{_EVERYDAY}=Liabilities:Example:Everyday", "--yes",
        ])
        rc, out, err = _run(["money", "review", "list", "--user", "u1", "--flag", "uncategorized"])
        assert rc == 0, err
        rows = list(_json_objects(out))
        assert [r["review_flags"] for r in rows] == [["uncategorized"]]

        rc, out, err = _run(["money", "review", "accept", "--user", "u1", str(rows[0]["id"])])
        assert rc == 0, err
        assert f"STATE: updated accepted ids={rows[0]['id']}" in out
        assert [flags for _, flags in _stored_rows(import_ctx.db_path)] == ["[]"]

    def test_accepting_an_unknown_row_is_refused(self, import_ctx):
        rc, _, err = _run(["money", "review", "accept", "--user", "u1", "999"])
        assert rc == 2
        assert "999" in err


class TestImportAccountsVerbs:
    def test_add_list_update_remove(self, import_ctx):
        rc, out, err = _run([
            "money", "import-accounts", "add", "--user", "u1",
            "--source-account", _EVERYDAY, "--label", "Everyday",
            "--ledger-account", "household=Liabilities:Example:Everyday",
            "--starts-on", "2026-12-01",
        ])
        assert rc == 0, err
        assert "STATE: created import account id=" in out
        rc, out, _ = _run(["money", "import-accounts", "list", "--user", "u1"])
        (row,) = _json_objects(out)
        assert (row["source"], row["label"], row["starts_on"]) == (
            _FULLVIEW, "Everyday", "2026-12-01",
        )

        rc, out, err = _run([
            "money", "import-accounts", "update", "--user", "u1", "--id", str(row["id"]),
            "--disabled",
        ])
        assert rc == 0, err
        assert config_store.list_import_accounts(import_ctx.db_path)[0]["enabled"] is False

        rc, out, _ = _run([
            "money", "import-accounts", "remove", "--user", "u1", "--id", str(row["id"]),
        ])
        assert "STATE: removed" in out
        assert config_store.list_import_accounts(import_ctx.db_path) == []

    def test_ends_on_replaces_and_tags(self, import_ctx):
        old = config_store.create_import_account(
            import_ctx.db_path, source="monarch-api", source_account="160000000000000101",
        )
        rc, out, err = _run([
            "money", "import-accounts", "add", "--user", "u1",
            "--source-account", _EVERYDAY, "--starts-on", "2026-06-01",
            "--ends-on", "2027-01-01", "--replaces", str(old["id"]), "--tag", "consulting", "--tag", "travel",
        ])
        assert rc == 0, err
        new = next(a for a in config_store.list_import_accounts(import_ctx.db_path)
                   if a["source"] == _FULLVIEW)
        assert (new["starts_on"], new["ends_on"], new["tags"]) == (
            "2026-06-01", "2027-01-01", ["consulting", "travel"],
        )
        assert config_store.get_import_account(import_ctx.db_path, old["id"])["ends_on"] == (
            "2026-06-01"
        )
        rc, _, err = _run([
            "money", "import-accounts", "update", "--user", "u1", "--id", str(new["id"]),
            "--tag", "consulting",
        ])
        assert rc == 0, err
        assert config_store.get_import_account(import_ctx.db_path, new["id"])["tags"] == ["consulting"]
        rc, _, err = _run([
            "money", "import-accounts", "update", "--user", "u1", "--id", str(new["id"]),
            "--no-tags",
        ])
        assert rc == 0, err
        assert config_store.get_import_account(import_ctx.db_path, new["id"])["tags"] == []
        refusal = _argparse_refusal([
            "money", "import-accounts", "update", "--user", "u1", "--id", str(new["id"]),
            "--tag", "consulting", "--no-tags",
        ])
        assert "--no-tags: not allowed with argument --tag" in refusal

    def test_an_unknown_ledger_is_refused(self, import_ctx):
        rc, _, err = _run([
            "money", "import-accounts", "add", "--user", "u1", "--source-account", _EVERYDAY,
            "--ledger-account", "nowhere=Liabilities:Example:Everyday",
        ])
        assert rc == 2
        assert config_store.list_import_accounts(import_ctx.db_path) == []


class TestLedgerRoutesVerbs:
    def test_set_and_list(self, import_ctx):
        rc, out, err = _run([
            "money", "ledger-routes", "set", "--user", "u1", "--ledger", "household",
            "--takes", "all",
        ])
        assert rc == 0, err
        rc, out, err = _run([
            "money", "ledger-routes", "set", "--user", "u1", "--ledger", "studio",
            "--takes", "tagged", "--tag", "business",
            "--default-contra", "Equity:Owner-Contributions",
        ])
        assert rc == 0, err
        assert "STATE: updated ledger route ledger=studio takes=tagged" in out
        rc, out, _ = _run(["money", "ledger-routes", "list", "--user", "u1"])
        routes = {r["ledger"]: r for r in _json_objects(out)}
        assert routes["household"]["takes"] == "all"
        assert (routes["studio"]["tag"], routes["studio"]["hold_model_routing"]) == (
            "business", True,
        )

        rc, out, err = _run([
            "money", "ledger-routes", "set", "--user", "u1", "--ledger", "studio",
            "--takes", "none",
        ])
        assert rc == 0, err
        rc, out, _ = _run(["money", "ledger-routes", "list", "--user", "u1"])
        assert [r["ledger"] for r in _json_objects(out)] == ["household"]

    def test_a_tagged_route_needs_its_contra(self, import_ctx):
        rc, _, err = _run([
            "money", "ledger-routes", "set", "--user", "u1", "--ledger", "studio",
            "--takes", "tagged", "--tag", "business",
        ])
        assert rc == 2
        assert config_store.list_ledger_routes(import_ctx.db_path) == []


class TestCategoriesConvertMonarch:
    """``istota money categories convert-monarch``: proposal, check, apply, revert."""

    def _rule(self, ctx, name, account):
        return config_store.create_transaction_rule(
            ctx.db_path, source="monarch-api", origin="migrated",
            conditions=[{"field": "category", "op": "iexact", "value": name}],
            actions=[{"type": "book", "ledger": "studio", "slot": "posting",
                      "account": account}],
        )

    def _setup(self, ctx):
        config_store.upsert_monarch_profile(ctx.db_path, "studio", ledger="studio")
        return self._rule(ctx, "Studio Rent", "Expenses:Rent")

    def _proposal(self):
        rc, out, err = _run(["money", "categories", "convert-monarch", "--user", "u1"])
        assert rc == 0, err
        return json.loads(out)

    def test_proposal_check_apply_and_revert(self, patched_loader, tmp_path):
        rule = self._setup(patched_loader)
        plan = self._proposal()
        assert [e["monarch_names"] for e in plan["entries"]] == [["Studio Rent"]]
        plan_path = tmp_path / "plan.json"
        plan_path.write_text(json.dumps(plan))

        rc, out, err = _run([
            "money", "categories", "convert-monarch", "--user", "u1",
            "--check", str(plan_path),
        ])
        assert rc == 0, err
        assert json.loads(out)["checked"] is True
        assert config_store.get_transaction_rule(
            patched_loader.db_path, rule["id"],
        )["actions"] == rule["actions"]

        rc, out, err = _run([
            "money", "categories", "convert-monarch", "--user", "u1",
            "--apply", str(plan_path),
        ])
        assert rc == 0, err
        assert "STATE: updated" in out and "1 rules" in out
        converted = config_store.get_transaction_rule(patched_loader.db_path, rule["id"])
        assert converted["actions"][0]["type"] == "category"

        rc, out, err = _run([
            "money", "categories", "convert-monarch", "--user", "u1", "--revert",
        ])
        assert rc == 0, err
        assert "STATE: updated" in out
        assert config_store.get_transaction_rule(
            patched_loader.db_path, rule["id"],
        )["actions"] == rule["actions"]

    def test_a_stale_plan_is_refused_naming_the_rule(self, patched_loader, tmp_path):
        rule = self._setup(patched_loader)
        plan_path = tmp_path / "plan.json"
        plan_path.write_text(json.dumps(self._proposal()))
        config_store.update_transaction_rule(
            patched_loader.db_path, rule["id"], source="monarch-api", origin="migrated",
            priority=120, conditions=rule["conditions"], actions=rule["actions"],
        )
        rc, _, err = _run([
            "money", "categories", "convert-monarch", "--user", "u1",
            "--apply", str(plan_path),
        ])
        assert rc == 2
        assert f"rule {rule['id']}" in err

    def test_a_refused_check_prints_each_case(self, patched_loader, tmp_path):
        self._setup(patched_loader)
        self._rule(patched_loader, "Studio Rent and Utilities", "Expenses:Utilities")
        plan = self._proposal()
        keep, drop = plan["entries"]
        keep["monarch_names"] += drop["monarch_names"]
        keep["rule_ids"] += drop["rule_ids"]
        plan["entries"] = [keep]
        plan_path = tmp_path / "plan.json"
        plan_path.write_text(json.dumps(plan))
        rc, _, err = _run([
            "money", "categories", "convert-monarch", "--user", "u1",
            "--check", str(plan_path),
        ])
        assert rc == 2
        assert "Studio Rent and Utilities" in err

    def test_an_unreadable_plan_is_an_error(self, patched_loader, tmp_path):
        self._setup(patched_loader)
        plan_path = tmp_path / "plan.json"
        plan_path.write_text("{not json")
        rc, _, err = _run([
            "money", "categories", "convert-monarch", "--user", "u1",
            "--apply", str(plan_path),
        ])
        assert rc == 2
        assert "plan" in err

    def test_category_map_verbs_and_import_refuse_after_conversion(
        self, patched_loader, tmp_path,
    ):
        self._setup(patched_loader)
        plan_path = tmp_path / "plan.json"
        plan_path.write_text(json.dumps(self._proposal()))
        assert _run([
            "money", "categories", "convert-monarch", "--user", "u1",
            "--apply", str(plan_path),
        ])[0] == 0

        for argv in (
            ["set", "--category", "Hobbies", "--account", "Expenses:Hobbies"],
            ["unset", "--category", "Hobbies"],
        ):
            rc, _, err = _run([
                "money", "monarch", "category-map", argv[0], "--user", "u1",
                "--profile", "studio", *argv[1:],
            ])
            assert rc == 2
            assert "Categories" in err

        toml_path = tmp_path / "monarch.toml"
        toml_path.write_text(
            '[monarch.profiles.studio]\nledger = "studio"\n'
            '[monarch.profiles.studio.categories]\n"Studio Rent" = "Expenses:Rent"\n',
        )
        rc, _, err = _run([
            "money", "config", "import", "--user", "u1",
            "--file", str(toml_path), "--section", "monarch",
        ])
        assert rc == 2
        assert "Categories" in err
        assert config_store.get_category_map(patched_loader.db_path, "studio") == {}


class TestMonarchSwitchAndBackfill:
    """``istota money monarch switch-to-store`` and ``monarch backfill``."""

    _FETCH = "istota.money.core.transactions.fetch_monarch_transactions"
    _PAGES = "istota.money.core.importers.monarch_api._fetch_all_pages"
    _CLIENT = "istota.money.core.importers.monarch_api._build_client"
    _CARD = "160000000000000101"

    def _payload(self, txn_id, when=None):
        from datetime import date

        return {
            "id": txn_id, "date": when or date.today().isoformat(), "amount": -4.5,
            "pending": False, "merchant": {"name": "Riverside Coffee"},
            "plaidName": "RIVERSIDE COFFEE", "category": {"name": "Coffee Shops"},
            "account": {"id": self._CARD, "displayName": "Everyday Card"},
            "notes": "", "tags": [],
        }

    @pytest.fixture
    def ready(self, import_ctx):
        config_store.upsert_monarch_profile(import_ctx.db_path, "studio", ledger="studio")
        config_store.add_tag_filter(import_ctx.db_path, "studio", "include", "Studio Work")
        config_store.create_import_account(
            import_ctx.db_path, source="monarch-api", source_account=self._CARD,
            label="Everyday Card", ledgers={"household": "Liabilities:Example:Everyday"},
        )
        return import_ctx

    def _switch(self, argv, payloads):
        # No --cutover: it defaults to today in the user's timezone, which
        # the machine's date need not be.
        with patch(self._FETCH) as fetch:
            fetch.return_value = payloads
            return _run(["money", "monarch", "switch-to-store", "--user", "u1", *argv])

    def test_dry_run_prints_the_plan_and_writes_nothing(self, ready):
        rc, out, err = self._switch(["--dry-run"], [self._payload("m-1")])
        assert rc == 0, err
        plan = json.loads(out)
        assert plan["ready"] is True
        assert {r["ledger"] for r in plan["routes"]} == {"household", "studio"}
        assert config_store.monarch_intake_mode(ready.db_path) == "profiles"

    def test_apply_switches(self, ready):
        rc, out, err = self._switch([], [self._payload("m-1")])
        assert rc == 0, err
        assert "STATE: updated monarch intake_mode=store" in out
        assert config_store.monarch_intake_mode(ready.db_path) == "store"

    def test_an_unfinished_booking_pass_exits_non_zero(self, ready):
        from istota.money.core import intake

        with patch.object(intake, "sync_rows", side_effect=RuntimeError("disk full")):
            rc, out, err = self._switch([], [self._payload("m-1")])
        assert rc == 1
        assert "STATE: updated monarch intake_mode=store" in out
        assert "disk full" in err
        assert "next Monarch sync" in err
        assert config_store.monarch_intake_mode(ready.db_path) == "store"
        assert config_store.get_meta(ready.db_path, config_store.SWITCH_RESYNC_PENDING)

    def test_a_refused_apply_names_each_problem(self, ready):
        other = {**self._payload("m-2"),
                 "account": {"id": "160000000000000202", "displayName": "Studio Card"}}
        rc, _, err = self._switch([], [other])
        assert rc == 2
        assert "Studio Card" in err
        assert config_store.monarch_intake_mode(ready.db_path) == "profiles"

    def test_the_cutover_is_checked_against_the_users_date(self, ready):
        from datetime import date, timedelta

        theirs = date.today() + timedelta(days=1)
        with patch("istota.money._loader.user_today", return_value=theirs) as today, \
                patch(self._FETCH) as fetch:
            fetch.return_value = [self._payload("m-1")]
            rc, out, err = _run([
                "money", "monarch", "switch-to-store", "--user", "u1",
                "--cutover", theirs.isoformat(),
            ])
        assert rc == 0, err
        assert today.call_args.args[0] == "u1"
        assert f"cutover={theirs.isoformat()}" in out

    def test_a_future_cutover_is_refused(self, ready):
        rc, _, err = _run([
            "money", "monarch", "switch-to-store", "--user", "u1", "--cutover", "2999-01-01",
        ])
        assert rc == 2
        assert "cutover" in err
        assert config_store.monarch_intake_mode(ready.db_path) == "profiles"

    def test_backfill_refuses_before_the_switch(self, ready):
        rc, _, err = _run([
            "money", "monarch", "backfill", "--user", "u1", "--since", "2025-01-01",
        ])
        assert rc == 2
        assert "switch" in err

    def test_backfill_runs_after_the_switch(self, ready):
        self._switch([], [self._payload("m-1")])

        async def pages(_client, start, end):
            rows = [self._payload("b-1", "2025-01-20")]
            return [r for r in rows if start.isoformat() <= r["date"] <= end.isoformat()]

        with patch(self._CLIENT), patch(self._PAGES, side_effect=pages):
            rc, out, err = _run([
                "money", "monarch", "backfill", "--user", "u1",
                "--since", "2025-01-01", "--until", "2025-02-15",
            ])
        assert rc == 0, err
        result = json.loads(out)
        assert result["status"] == "ok"
        assert result["through"] == "2025-02-15"
        assert [m["inserted"] for m in result["months"]] == [1, 0]


class TestRevenueRegister:
    """`istota money revenue-register` through the operational passthrough (section 7)."""

    _TOML = (
        'default_entity = "jdg"\n\n'
        '[companies.jdg]\nname = "Jan Testowy Consulting"\ncurrency = "PLN"\n'
        'jurisdiction = "PL"\ntax_id = "5260000005"\nvat_status = "exempt_subjective"\n\n'
        '[companies.llc]\nname = "Plain LLC"\n\n'
        '[clients.krak]\nname = "Krakowska Pracownia"\ncountry = "PL"\n'
        'tax_id = "1111111111"\n'
    )

    def _seed(self, ctx):
        from istota.money import db
        from istota.money.work import ensure_store

        cfg = config_store.invoicing_config_from_toml_dict(tomli.loads(self._TOML))
        config_store.save_invoicing(ctx.db_path, cfg, replace_collections=True)
        snapshot = {
            "version": 1, "jurisdiction": "PL", "issue_date": "2027-05-10",
            "sale": {"date": "2027-05-10", "period": None}, "currency": "PLN",
            "buyer": {"name": "Krakowska Pracownia"},
            "lines": [{"net": "700.00", "ryczalt_rate": "12"},
                      {"net": "300.00", "ryczalt_rate": "8.5"}],
            "totals": [{"rate_code": "zw", "net": "1000.00", "vat": "0.00", "vat_pln": None}],
            "net_total": "1000.00", "gross_total": "1000.00", "fx": None,
        }
        with db.get_db(ensure_store(ctx.data_dir)) as conn:
            conn.execute(
                "INSERT INTO invoices (number, client, entity, issue_date, total, status, "
                "created_at, currency, tax_json) VALUES ('FV/1/2027', 'krak', 'jdg', "
                "'2027-05-10', 1000, 'open', '2027-05-10', 'PLN', ?)",
                (json.dumps(snapshot),),
            )

    @staticmethod
    def _run(args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli_money.dispatch_operational(
                "revenue-register", ["-u", "u1", *args], object(),
            ) or 0
        return rc, out.getvalue(), err.getvalue()

    def test_json(self, patched_loader):
        self._seed(patched_loader)
        rc, out, err = self._run(["--entity", "jdg", "--year", "2027"])
        assert rc == 0, err
        result = json.loads(out)
        assert result["status"] == "ok"
        assert [r["document"] for r in result["rows"]] == ["FV/1/2027"]
        assert result["totals"]["by_rate"] == {"12": "700.00", "8.5": "300.00"}
        assert result["exempt_limit"]["used"] == "1000.00"

    def test_csv_and_table(self, patched_loader):
        self._seed(patched_loader)
        base = ["--entity", "jdg", "--year", "2027"]
        rc, out, err = self._run([*base, "--format", "csv"])
        assert rc == 0, err
        header, row = out.splitlines()
        assert header.split(",")[:3] == ["Lp", "data wpisu", "data uzyskania przychodu"]
        assert row.startswith("1,2027-05-10,2027-05-10,FV/1/2027,Krakowska Pracownia,PLN")
        rc, out, err = self._run([*base, "--format", "table"])
        assert rc == 0, err
        assert "FV/1/2027" in out
        assert "12%: 700.00 PLN" in out

    def test_an_entity_without_a_polish_jurisdiction_is_refused(self, patched_loader):
        self._seed(patched_loader)
        rc, out, _err = self._run(["--entity", "llc", "--year", "2027"])
        assert json.loads(out)["status"] == "error"
        assert "Polish jurisdiction" in json.loads(out)["error"]


class TestGlobalOptionsBeforeThePeel:
    """ISSUE-1398: `istota -c PATH money …`, and the subcommand's own `-c`."""

    @pytest.fixture
    def main(self, monkeypatch):
        from istota import cli, cli_briefings

        def run(*argv):
            seen: dict = {}
            monkeypatch.setattr(cli, "load_config", lambda path: seen.setdefault("config", path))
            monkeypatch.setattr(
                cli, "setup_logging",
                lambda config, verbose=False, quiet_console=False: seen.setdefault(
                    "verbose", verbose),
            )
            monkeypatch.setattr(
                cli_money, "dispatch_operational",
                lambda name, args, config: seen.setdefault("argv", ["money", name, *args]) and 0,
            )
            monkeypatch.setattr(
                cli_briefings, "dispatch",
                lambda args, config: seen.setdefault("argv", ["briefings", *args]) and 0,
            )
            monkeypatch.setattr("sys.argv", ["istota", *argv])
            with pytest.raises(SystemExit) as exit_:
                cli.main()
            return exit_.value.code, seen

        return run

    @pytest.mark.parametrize("tail", [
        ["money", "work", "-u", "alice", "add", "-c", "acme"],
        ["money", "work", "-u", "alice", "add", "--client", "acme", "-v"],
        ["briefings", "sources", "add", "-u", "alice", "--config", "{}"],
    ])
    def test_what_follows_the_command_is_passed_on_unread(self, main, tail):
        assert main(*tail) == (0, {"config": None, "verbose": False, "argv": tail})

    @pytest.mark.parametrize("head, path, verbose", [
        (["-c", "a.toml"], "a.toml", False),
        (["-ca.toml", "-v"], "a.toml", True),
        (["--config=money", "--verbose"], "money", True),
        (["-v", "-c", "money"], "money", True),
    ])
    def test_the_globals_before_the_command_still_count(self, main, head, path, verbose):
        tail = ["money", "work", "list", "-u", "alice", "-c", "acme"]
        assert main(*head, *tail) == (
            0, {"config": Path(path), "verbose": verbose, "argv": tail},
        )

    def test_an_unknown_option_before_the_command_is_refused(self, main, capsys):
        code, seen = main("--bogus", "money", "work", "list", "-u", "alice")
        assert (code, "argv" in seen) == (2, False)
