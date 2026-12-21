"""Tests for money.config_store — DB-backed config storage."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from datetime import date
from decimal import Decimal

import tomli

import pytest

from istota.money import config_store as cs
from istota.money.core import rules as rule_engine
from istota.money.core.importers.base import NormalizedTransaction
from istota.money.core.transactions import (
    MONARCH_CATEGORY_MAP,
    account_component,
    map_monarch_category_with_config,
)
from istota.money.core.models import (
    ClientConfig,
    CompanyConfig,
    EarnerInputs,
    InvoicingConfig,
    MonarchConfig,
    MonarchCredentials,
    MonarchProfile,
    MonarchSyncSettings,
    MonarchTagFilters,
    ServiceConfig,
)


# Real-world TOML fixtures (sanitized) lifted from the production configs.

INVOICING_TOML = """\
accounting_path = "."
invoice_output = "invoices/generated"
next_invoice_number = 236

default_entity = "ochotona"
default_ar_account = "Assets:Accounts-Receivable"
default_bank_account = "Assets:Joint-Checking-Fidelity"
currency = "USD"

[companies.ochotona]
name = "Ochotona LLC"
address = "1 Sample St\\nCity, State 12345"
email = "billing@example.com"
payment_instructions = "Pay via ACH"
ar_account = "Assets:Accounts-Receivable"
bank_account = "Assets:Joint-Checking-Fidelity"
currency = "USD"

[companies.personal]
name = "Personal"
address = "1 Sample St"
email = "me@example.com"

[clients.acme]
name = "Acme Corp"
address = "100 Acme Way"
email = "ap@acme.example"
terms = "On receipt"
ar_account = "Assets:Accounts-Receivable"
entity = "ochotona"

[clients.acme.invoicing]
schedule = "monthly"
day = 1
ledger_posting = true
reminder_days = 5
notifications = "billing@example.com"
days_until_overdue = 30

[clients.globex]
name = "Globex"
terms = 30
entity = "personal"

[clients.globex.invoicing]
schedule = "monthly"
day = 15
separate = ["consulting", "training"]

[services.consulting]
display_name = "Consulting"
rate = 150.0
type = "hours"
income_account = "Income:Consulting"

[services.flat]
display_name = "Flat Project"
rate = 5000.0
type = "flat"
"""


TAX_TOML = """\
[tax]
filing_status = "mfj"
tax_year = 2026
state = "CA"

[tax.w2]
income = 80000
federal_withholding = 12000
state_withholding = 4000

[tax.estimated_payments]
federal = 5000
state = 1500

[tax.options]
enable_qbi_deduction = true

[tax.accounts]
se_income = ["Income:ScheduleC", "Income:Side"]
se_expenses = ["Expenses:Business"]

[tax.safe_harbor]
prior_year_federal_tax = 25000
prior_year_state_tax = 8000
prior_year_agi = 210000

[tax.rates]
ss_wage_base = 176100
ss_rate = 0.124
medicare_rate = 0.029
se_taxable_fraction = 0.9235
federal_standard_deduction = 30000
state_standard_deduction = 10726
federal_brackets = [[0, 0.1], [23850, 0.12], [96950, 0.22]]
state_brackets = [[0, 0.01], [21428, 0.02]]
"""


MONARCH_TOML = """\
[monarch.sync]
lookback_days = 30

[monarch.profiles.acme]
ledger = "acme"
default_account = "Assets:Acme:Bank"

[monarch.profiles.acme.tags]
include = ["Alice Business"]

[monarch.profiles.acme.accounts]
"Acme Visa" = "Liabilities:Acme:Visa"
"Acme Bank" = "Assets:Acme:Bank"

[monarch.profiles.acme.categories]
"Software" = "Expenses:Acme:Software"

[monarch.profiles.personal]
ledger = "personal"
lookback_days = 60
recategorize_account = "Expenses:Personal:Misc"

[monarch.profiles.personal.tags]
exclude = ["Hide"]

[monarch.profiles.personal.accounts]
"Fidelity VISA" = "Liabilities:Visa-Fidelity"
"""


class TestInitDb:
    def test_creates_all_tables(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with sqlite3.connect(db_path) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        for expected in (
            "schema_meta",
            "invoicing_settings", "invoicing_companies", "invoicing_clients",
            "invoicing_services",
            "tax_settings", "tax_account_patterns", "tax_year_rates",
            "monarch_settings", "monarch_profiles", "monarch_tag_filters",
            "transaction_rules_v2",
        ):
            assert expected in tables, f"missing table: {expected}"
        # Created for the two rule migrations and dropped once v2 has run.
        for gone in ("transaction_rules", "monarch_account_map", "monarch_category_map"):
            assert gone not in tables

    def test_idempotent(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        cs.init_db(db_path)  # no error
        assert cs.get_meta(db_path, "schema_version") == "1"

    def test_global_profile_row_present(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT name FROM monarch_profiles WHERE id = 0"
            ).fetchone()
        assert row[0] == "__global__"


class TestInitDbRunsOncePerFile:
    """ISSUE-616: every accessor calls `init_db`, and each call used to run the
    whole schema script, the migration and the seed again."""

    def _count_inits(self, monkeypatch):
        calls = []
        real = cs._migrate_transaction_rules

        def counting(conn):
            calls.append(1)
            return real(conn)

        monkeypatch.setattr(cs, "_migrate_transaction_rules", counting)
        return calls

    def test_repeated_accessors_initialise_once(self, tmp_path, monkeypatch):
        calls = self._count_inits(monkeypatch)
        db_path = tmp_path / "money.db"
        cs.load_invoicing(db_path)
        cs.load_tax(db_path)
        for _ in range(5):
            cs.get_meta(db_path, "schema_version")
        cs.init_db(db_path)
        assert len(calls) == 1

    def test_a_relative_and_absolute_spelling_share_one_init(
        self, tmp_path, monkeypatch,
    ):
        calls = self._count_inits(monkeypatch)
        monkeypatch.chdir(tmp_path)
        cs.init_db("money.db")
        cs.init_db(tmp_path / "money.db")
        assert len(calls) == 1

    def test_a_deleted_file_is_recreated(self, tmp_path, monkeypatch):
        """Callers rely on `init_db` to create a missing file, so the memo
        cannot outlive the file it describes."""
        calls = self._count_inits(monkeypatch)
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        for suffix in ("", "-wal", "-shm"):
            (tmp_path / f"money.db{suffix}").unlink(missing_ok=True)
        assert cs.get_meta(db_path, "schema_version") == "1"
        assert len(calls) == 2

    def test_a_failed_migration_is_retried_on_the_next_call(
        self, tmp_path, monkeypatch,
    ):
        """An init whose migration was swallowed is not recorded as done, so
        the next accessor tries again as it did before the memo."""
        db_path = tmp_path / "money.db"
        legacy_db(db_path, categories={"Software": "Expenses:Software"})

        def boom(mapping):
            raise RuntimeError("migration exploded")

        monkeypatch.setattr(cs, "_emit_map_entries", boom)
        cs.init_db(db_path)
        assert cs.get_meta(db_path, cs._RULES_MIGRATION_SENTINEL) is None
        monkeypatch.undo()
        cs.load_monarch(db_path)
        assert cs.get_meta(db_path, cs._RULES_MIGRATION_SENTINEL) is not None

    def test_an_initialised_wal_file_is_not_switched_again(
        self, tmp_path, monkeypatch,
    ):
        """Setting journal_mode takes a write lock; an init must not issue it
        against a file already in WAL."""
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        cs._INITIALISED.clear()
        statements = []
        real_connect = cs._connect

        from contextlib import contextmanager

        @contextmanager
        def tracing(path):
            with real_connect(path) as conn:
                conn.set_trace_callback(statements.append)
                yield conn

        monkeypatch.setattr(cs, "_connect", tracing)
        cs.init_db(db_path)
        assert not any(
            s.upper().replace(" ", "").startswith("PRAGMAJOURNAL_MODE=")
            for s in statements
        )

    def test_two_processes_initialising_one_fresh_file_both_succeed(
        self, tmp_path,
    ):
        """The web unit and the scheduler each keep their own memo, so either
        may be first to initialise a user's file, or both at once. Racing the
        WAL switch on a fresh file answered "database is locked" past the busy
        handler; with a bare `PRAGMA journal_mode=WAL` this failed about one
        run in seven, so it is a probabilistic guard, not a deterministic one."""
        import subprocess
        import sys

        db_path = tmp_path / "money.db"
        go = tmp_path / "go"
        script = (
            "import os, sys, time\n"
            "from istota.money import config_store as cs\n"
            "while not os.path.exists(sys.argv[2]): time.sleep(0.001)\n"
            "cs.init_db(sys.argv[1])\n"
            "print(cs.get_meta(sys.argv[1], cs._RULES_MIGRATION_SENTINEL) is not None)\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(db_path), str(go)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(4)
        ]
        go.touch()
        results = [p.communicate(timeout=60) for p in procs]
        for proc, (out, err) in zip(procs, results):
            assert proc.returncode == 0, err
            assert out.strip() == "True"
            assert "Traceback" not in err, err
        with sqlite3.connect(db_path) as conn:
            seeded = conn.execute(
                "SELECT COUNT(*) FROM transaction_rules_v2 "
                "WHERE origin = 'seed' AND source = ''"
            ).fetchone()[0]
            fidelity = conn.execute(
                "SELECT COUNT(*) FROM transaction_rules_v2 "
                "WHERE origin = 'seed' AND source = ?", (cs.FIDELITY_SOURCE,),
            ).fetchone()[0]
            globals_ = conn.execute(
                "SELECT COUNT(*) FROM monarch_profiles WHERE id = 0"
            ).fetchone()[0]
        assert seeded == len(MONARCH_CATEGORY_MAP)
        assert fidelity == len(cs.fidelity_category_pairs())
        assert globals_ == 1


class TestInvoicingRoundTrip:
    def test_round_trip_dict_save_load(self, tmp_path):
        data = tomli.loads(INVOICING_TOML)
        cfg = cs.invoicing_config_from_toml_dict(data)
        db_path = tmp_path / "money.db"
        cs.save_invoicing(db_path, cfg)
        loaded = cs.load_invoicing(db_path)

        assert loaded.accounting_path == "."
        assert loaded.next_invoice_number == 236
        assert loaded.default_entity == "ochotona"
        assert loaded.default_bank_account == "Assets:Joint-Checking-Fidelity"
        assert loaded.currency == "USD"

        assert set(loaded.companies) == {"ochotona", "personal"}
        assert loaded.companies["ochotona"].bank_account == "Assets:Joint-Checking-Fidelity"
        assert loaded.company.key == "ochotona"

        assert set(loaded.clients) == {"acme", "globex"}
        acme = loaded.clients["acme"]
        assert acme.terms == "On receipt"
        assert acme.schedule == "monthly"
        assert acme.schedule_day == 1
        assert acme.ledger_posting is True
        assert acme.reminder_days == 5
        assert acme.notifications == "billing@example.com"
        assert acme.days_until_overdue == 30

        globex = loaded.clients["globex"]
        assert globex.terms == 30
        assert globex.schedule_day == 15
        assert globex.separate == ["consulting", "training"]

        assert set(loaded.services) == {"consulting", "flat"}
        assert loaded.services["consulting"].rate == 150.0
        assert loaded.services["flat"].type == "flat"

    def test_to_toml_dict_round_trip(self, tmp_path):
        data = tomli.loads(INVOICING_TOML)
        cfg = cs.invoicing_config_from_toml_dict(data)
        out = cs.invoicing_to_toml_dict(cfg)
        # Re-hydrate, save+load, render again — should match the first render.
        cfg2 = cs.invoicing_config_from_toml_dict(out)
        db_path = tmp_path / "money.db"
        cs.save_invoicing(db_path, cfg2)
        roundtripped = cs.load_invoicing(db_path)
        out2 = cs.invoicing_to_toml_dict(roundtripped)
        assert out == out2

    def test_legacy_company_block(self, tmp_path):
        toml = (
            'accounting_path = "."\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "Default Co"\n\n'
            '[clients.foo]\nname = "Foo"\n\n'
            '[services.bar]\ndisplay_name = "Bar"\nrate = 100\n'
        )
        cfg = cs.invoicing_config_from_toml_dict(tomli.loads(toml))
        assert "default" in cfg.companies
        assert cfg.companies["default"].name == "Default Co"


class TestInvoicingGranular:
    def test_upsert_company_create_then_update_then_noop(self, tmp_path):
        db_path = tmp_path / "money.db"
        comp, state = cs.upsert_company(db_path, "acme", name="Acme")
        assert state == "created"
        comp, state = cs.upsert_company(db_path, "acme", address="123 St")
        assert state == "updated"
        assert comp.address == "123 St"
        comp, state = cs.upsert_company(db_path, "acme", address="123 St")
        assert state == "noop"

    def test_delete_company(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_company(db_path, "acme", name="Acme")
        assert cs.delete_company(db_path, "acme") is True
        assert cs.delete_company(db_path, "acme") is False

    def test_upsert_client(self, tmp_path):
        db_path = tmp_path / "money.db"
        client, state = cs.upsert_client(db_path, "acme", name="Acme")
        assert state == "created"
        client, state = cs.upsert_client(db_path, "acme", terms="NET 15")
        assert state == "updated"
        assert client.terms == "NET 15"

    def test_upsert_service(self, tmp_path):
        db_path = tmp_path / "money.db"
        svc, state = cs.upsert_service(db_path, "consulting",
                                       display_name="Consulting", rate=150.0)
        assert state == "created"
        assert svc.rate == 150.0


class TestTaxRoundTrip:
    def test_round_trip(self, tmp_path):
        data = tomli.loads(TAX_TOML)
        cfg = cs.tax_config_from_toml_dict(data)
        db_path = tmp_path / "money.db"
        # The TOML importer's path: these rates really are the user's own, for
        # this config's own year and filing status.
        cs.save_tax(db_path, cfg, write_overrides=True)
        loaded = cs.load_tax(db_path)

        assert loaded.filing_status == "mfj"
        assert loaded.tax_year == 2026
        assert loaded.you.wages == 80000
        assert loaded.federal_estimated_paid == 5000
        assert loaded.enable_qbi_deduction is True
        assert sorted(loaded.se_income_accounts) == [
            "Income:ScheduleC", "Income:Side",
        ]
        assert loaded.prior_year_federal_tax == 25000
        assert loaded.prior_year_agi == 210000
        assert loaded.federal_standard_deduction == 30000.0
        assert loaded.state == "CA"
        assert loaded.state_standard_deduction == 10726.0
        assert loaded.federal_brackets == [[0, 0.1], [23850, 0.12], [96950, 0.22]]
        assert loaded.ss_wage_base == 176100

    def test_to_toml_dict_round_trip(self, tmp_path):
        data = tomli.loads(TAX_TOML)
        cfg = cs.tax_config_from_toml_dict(data)
        out = cs.tax_to_toml_dict(cfg)
        cfg2 = cs.tax_config_from_toml_dict(out)
        db_path = tmp_path / "money.db"
        cs.save_tax(db_path, cfg2, write_overrides=True)
        roundtripped = cs.load_tax(db_path)
        out2 = cs.tax_to_toml_dict(roundtripped)
        assert out == out2

    def test_patterns_add_remove(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.add_tax_pattern(db_path, "se_income", "Income:Consulting")
        assert cs.add_tax_pattern(db_path, "se_income", "Income:Side") == "created"
        assert cs.add_tax_pattern(db_path, "se_income", "Income:Side") == "noop"
        patterns = cs.list_tax_patterns(db_path)
        assert "Income:Side" in patterns["se_income"]
        assert cs.remove_tax_pattern(db_path, "se_income", "Income:Side") is True

    def test_year_rates_upsert(self, tmp_path):
        db_path = tmp_path / "money.db"
        state = cs.upsert_tax_year_rates(
            db_path, 2026,
            ss_wage_base=176100, ss_rate=0.124, federal_standard_deduction=30000,
        )
        assert state == "created"
        state = cs.upsert_tax_year_rates(
            db_path, 2026, federal_standard_deduction=30000,
        )
        assert state == "noop"
        state = cs.upsert_tax_year_rates(db_path, 2026, ca_standard_deduction=10726)
        assert state == "updated"


class TestMonarchRoundTrip:
    def test_round_trip(self, tmp_path):
        data = tomli.loads(MONARCH_TOML)
        cfg = cs.monarch_config_from_toml_dict(data)
        db_path = tmp_path / "money.db"
        cs.save_monarch(db_path, cfg)
        loaded = cs.load_monarch(db_path)

        assert loaded.sync.lookback_days == 30
        # Profiles preserved
        names = sorted(p.name for p in loaded.profiles)
        assert names == ["acme", "personal"]

        acme = next(p for p in loaded.profiles if p.name == "acme")
        assert acme.ledger == "acme"
        assert acme.sync.default_account == "Assets:Acme:Bank"
        assert acme.tags.include == ["Alice Business"]
        assert acme.accounts == {
            "Acme Visa": "Liabilities:Acme:Visa",
            "Acme Bank": "Assets:Acme:Bank",
        }
        assert acme.categories == {"Software": "Expenses:Acme:Software"}

        personal = next(p for p in loaded.profiles if p.name == "personal")
        assert personal.sync.lookback_days == 60
        assert personal.sync.recategorize_account == "Expenses:Personal:Misc"
        assert personal.tags.exclude == ["Hide"]

    def test_to_toml_dict_round_trip(self, tmp_path):
        data = tomli.loads(MONARCH_TOML)
        cfg = cs.monarch_config_from_toml_dict(data)
        out = cs.monarch_to_toml_dict(cfg)
        cfg2 = cs.monarch_config_from_toml_dict(out)
        db_path = tmp_path / "money.db"
        cs.save_monarch(db_path, cfg2)
        roundtripped = cs.load_monarch(db_path)
        out2 = cs.monarch_to_toml_dict(roundtripped)
        assert out == out2

    def test_credentials_omitted_from_export(self, tmp_path):
        cfg = MonarchConfig(
            credentials=MonarchCredentials(session_id="s", csrftoken="c"),
            sync=MonarchSyncSettings(),
            accounts={}, categories={}, tags=MonarchTagFilters(),
            profiles=[],
        )
        out = cs.monarch_to_toml_dict(cfg)
        assert "session_id" not in out["monarch"]
        assert "csrftoken" not in out["monarch"]

    def test_credentials_loaded_from_secrets(self, tmp_path):
        db_path = tmp_path / "money.db"
        cfg = MonarchConfig(
            credentials=MonarchCredentials(),
            sync=MonarchSyncSettings(),
            accounts={}, categories={}, tags=MonarchTagFilters(),
            profiles=[],
        )
        cs.save_monarch(db_path, cfg)
        loaded = cs.load_monarch(
            db_path,
            secrets={"monarch": {"session_id": "SID-x", "csrftoken": "CSRF-y"}},
        )
        assert loaded.credentials.session_id == "SID-x"
        assert loaded.credentials.csrftoken == "CSRF-y"


class TestMonarchGranular:
    def test_profile_lifecycle(self, tmp_path):
        db_path = tmp_path / "money.db"
        prof, state = cs.upsert_monarch_profile(
            db_path, "acme", ledger="acme",
        )
        assert state == "created"
        assert prof["ledger"] == "acme"
        prof, state = cs.upsert_monarch_profile(
            db_path, "acme", lookback_days=60,
        )
        assert state == "updated"
        assert cs.delete_monarch_profile(db_path, "acme") is True
        assert cs.delete_monarch_profile(db_path, "acme") is False

    @pytest.mark.parametrize("name", ["__global__", "GLOBAL"])
    def test_a_reserved_name_cannot_be_created_or_edited(self, tmp_path, name):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="reserved|invalid"):
            cs.upsert_monarch_profile(db_path, name, ledger="acme")
        assert cs.list_monarch_profiles(db_path) == []

    def test_an_existing_name_is_refused_only_when_create_only(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_monarch_profile(db_path, "acme", ledger="acme")
        with pytest.raises(cs.KeyExistsError):
            cs.upsert_monarch_profile(db_path, "acme", create_only=True, ledger="b")
        _, state = cs.upsert_monarch_profile(db_path, "acme", ledger="b")
        assert state == "updated"

    def test_global_profile_cannot_be_deleted(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        assert cs.delete_monarch_profile(db_path, "__global__") is False

    def test_account_map_set_unset(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_monarch_profile(db_path, "acme", ledger="acme")
        assert cs.set_account_map_entry(
            db_path, "acme", "Visa", "Liabilities:Visa",
        ) == "created"
        assert cs.set_account_map_entry(
            db_path, "acme", "Visa", "Liabilities:Visa",
        ) == "noop"
        assert cs.set_account_map_entry(
            db_path, "acme", "Visa", "Liabilities:NewVisa",
        ) == "updated"
        assert cs.get_account_map(db_path, "acme") == {
            "Visa": "Liabilities:NewVisa",
        }
        assert cs.unset_account_map_entry(db_path, "acme", "Visa") is True

    def test_account_map_global_scope(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.set_account_map_entry(db_path, None, "Bank", "Assets:Bank")
        assert cs.get_account_map(db_path, None) == {"Bank": "Assets:Bank"}

    def test_unknown_profile_raises(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with pytest.raises(ValueError, match="nonexistent"):
            cs.set_account_map_entry(db_path, "nonexistent", "X", "Assets:Bank")

    def test_map_rejects_unparseable_account(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with pytest.raises(ValueError, match="category-map"):
            cs.set_category_map_entry(
                db_path, None, "Internet Services (Reimbursed)",
                "Expenses:Uncategorized:InternetServices(Reimbursed)",
            )
        with pytest.raises(ValueError, match="account-map"):
            cs.set_account_map_entry(db_path, None, "Visa", "Liabilities Visa")
        with pytest.raises(ValueError, match="category-map"):
            cs.replace_category_map(db_path, None, {"Fees": "Expenses:Fees (Bank)"})
        assert cs.get_category_map(db_path, None) == {}

    def test_map_accepts_valid_account(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.set_category_map_entry(
            db_path, None, "Internet Services (Reimbursed)",
            "Expenses:Internet-Services",
        )
        assert cs.get_category_map(db_path, None) == {
            "Internet Services (Reimbursed)": "Expenses:Internet-Services",
        }

    def test_tag_filters(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_monarch_profile(db_path, "acme", ledger="acme")
        assert cs.add_tag_filter(db_path, "acme", "include", "Biz") == "created"
        assert cs.add_tag_filter(db_path, "acme", "include", "Biz") == "noop"
        assert cs.get_tag_filters(db_path, "acme") == {
            "include": ["Biz"], "exclude": [],
        }
        assert cs.remove_tag_filter(db_path, "acme", "include", "Biz") is True


class TestSchemaMeta:
    def test_has_data_helpers(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        assert cs.has_invoicing_data(db_path) is False
        assert cs.has_tax_data(db_path) is False
        assert cs.has_monarch_data(db_path) is False
        cs.upsert_client(db_path, "acme", name="Acme")
        assert cs.has_invoicing_data(db_path) is True

    def test_meta_set_get(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        cs.set_meta(db_path, "test_key", "test_value")
        assert cs.get_meta(db_path, "test_key") == "test_value"


class TestReplaceVsMerge:
    def test_save_replace_truncates(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_client(db_path, "old", name="Old Client")
        new_cfg = InvoicingConfig(
            accounting_path=".",
            invoice_output="invoices/generated",
            next_invoice_number=1,
            company=CompanyConfig(name="X", key="x"),
            clients={"new": ClientConfig(key="new", name="New")},
            services={},
            companies={"x": CompanyConfig(name="X", key="x")},
            default_entity="x",
        )
        cs.save_invoicing(db_path, new_cfg, replace_collections=True)
        loaded = cs.load_invoicing(db_path)
        assert set(loaded.clients) == {"new"}

    def test_save_merge_preserves_existing(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_client(db_path, "old", name="Old Client")
        new_cfg = InvoicingConfig(
            accounting_path=".",
            invoice_output="invoices/generated",
            next_invoice_number=1,
            company=CompanyConfig(name="X", key="x"),
            clients={"new": ClientConfig(key="new", name="New")},
            services={},
            companies={"x": CompanyConfig(name="X", key="x")},
            default_entity="x",
        )
        cs.save_invoicing(db_path, new_cfg, replace_collections=False)
        loaded = cs.load_invoicing(db_path)
        assert {"new", "old"} <= set(loaded.clients)


# =============================================================================
# Regression tests from mulder/scully review
# =============================================================================


class TestPriorYearAgi:
    """Unset is None, and 0 or a loss is a value (#1044)."""

    def test_unset_loads_as_none(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.save_tax(db_path, cs.load_tax(db_path))
        assert cs.load_tax(db_path).prior_year_agi is None
        assert "safe_harbor" not in cs.tax_to_toml_dict(cs.load_tax(db_path))["tax"]

    @pytest.mark.parametrize("agi", [0, -12_500, 75_000.5])
    def test_zero_and_negative_are_stored(self, tmp_path, agi):
        db_path = tmp_path / "money.db"
        cfg = cs.load_tax(db_path)
        cfg.prior_year_agi = agi
        cs.save_tax(db_path, cfg)
        assert cs.load_tax(db_path).prior_year_agi == agi
        assert cs.tax_to_toml_dict(cfg)["tax"]["safe_harbor"] == {"prior_year_agi": agi}

    def test_none_clears_it(self, tmp_path):
        db_path = tmp_path / "money.db"
        cfg = cs.load_tax(db_path)
        cfg.prior_year_agi = 200_000
        cs.save_tax(db_path, cfg)
        cfg.prior_year_agi = None
        cs.save_tax(db_path, cfg)
        assert cs.load_tax(db_path).prior_year_agi is None


class TestPriorYearStateAgi:
    """Carried exactly like the federal prior-year AGI: 0 and a loss are values."""

    def test_unset_loads_as_none(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.save_tax(db_path, cs.load_tax(db_path))
        assert cs.load_tax(db_path).prior_year_state_agi is None

    @pytest.mark.parametrize("agi", [0, -12_500, 75_000.5])
    def test_zero_and_negative_are_stored_and_exported(self, tmp_path, agi):
        db_path = tmp_path / "money.db"
        cfg = cs.load_tax(db_path)
        cfg.prior_year_state_agi = agi
        cs.save_tax(db_path, cfg)
        assert cs.load_tax(db_path).prior_year_state_agi == agi
        exported = cs.tax_to_toml_dict(cfg)
        assert exported["tax"]["safe_harbor"] == {"prior_year_state_agi": agi}
        assert cs.tax_config_from_toml_dict(exported).prior_year_state_agi == agi

    def test_none_clears_it_and_leaves_the_federal_one(self, tmp_path):
        db_path = tmp_path / "money.db"
        cfg = cs.load_tax(db_path)
        cfg.prior_year_agi = 200_000
        cfg.prior_year_state_agi = 190_000
        cs.save_tax(db_path, cfg)
        cfg.prior_year_state_agi = None
        cs.save_tax(db_path, cfg)
        loaded = cs.load_tax(db_path)
        assert loaded.prior_year_state_agi is None
        assert loaded.prior_year_agi == 200_000

    def test_import_refuses_a_non_finite_value(self):
        with pytest.raises(ValueError, match="prior_year_state_agi"):
            cs.checked_tax_config_from_toml(
                {"tax": {"safe_harbor": {"prior_year_state_agi": float("inf")}}},
            )


class TestValidateTaxAmounts:
    """A stored non-finite amount 500s the estimate on the way out."""

    @pytest.mark.parametrize("key", [
        "federal_estimated_paid", "state_estimated_paid",
        "prior_year_federal_tax", "prior_year_state_tax", "prior_year_agi",
        "prior_year_state_agi",
    ])
    @pytest.mark.parametrize("bad", [
        float("inf"), float("nan"), "100", True, 10**400, 1.7e308,
    ])
    def test_refuses(self, key, bad):
        with pytest.raises(ValueError, match=key):
            cs.validate_tax_amounts({key: bad})

    def test_accepts_numbers_and_none(self):
        cs.validate_tax_amounts({
            "federal_estimated_paid": 1, "prior_year_federal_tax": 2.5,
            "prior_year_agi": -10, "prior_year_state_tax": None,
            "filing_status": "anything",  # not an amount: not this check's
        })


def _tax_settings(db_path) -> dict:
    with sqlite3.connect(db_path) as conn:
        return dict(conn.execute("SELECT key, value FROM tax_settings").fetchall())


class TestTaxEarners:
    """Each spouse's inputs live in their own `tax_settings` keys."""

    def test_every_key_round_trips(self, tmp_path):
        db_path = tmp_path / "money.db"
        cfg = cs.load_tax(db_path)
        cfg.you = EarnerInputs(
            wages=90_000, ss_wages=85_000, federal_withholding=12_000,
            state_withholding=4_000, w2_months=9,
        )
        cfg.spouse = EarnerInputs(
            wages=60_000, ss_wages=55_000, federal_withholding=7_000,
            state_withholding=2_500, w2_months=6, se_income_ytd=-3_000,
        )
        cs.save_tax(db_path, cfg)

        assert _tax_settings(db_path) == {
            "filing_status": '"mfj"', "tax_year": "2026", "state": '""',
            "w2.income": "90000", "w2.ss_wages": "85000",
            "w2.federal_withholding": "12000", "w2.state_withholding": "4000",
            "w2.months": "9",
            "spouse.w2.income": "60000", "spouse.w2.ss_wages": "55000",
            "spouse.w2.federal_withholding": "7000",
            "spouse.w2.state_withholding": "2500", "spouse.w2.months": "6",
            "spouse.se.income_ytd": "-3000",
        }
        loaded = cs.load_tax(db_path)
        assert loaded.you == cfg.you
        assert loaded.spouse == cfg.spouse

    def test_defaults_are_not_stored_and_load_back(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.save_tax(db_path, cs.load_tax(db_path))
        assert set(_tax_settings(db_path)) == {"filing_status", "tax_year", "state"}
        loaded = cs.load_tax(db_path)
        assert loaded.you == EarnerInputs()
        assert loaded.spouse == EarnerInputs()
        assert loaded.spouse.w2_months == 12
        assert loaded.you.ss_wages is None

    def test_twelve_months_deletes_the_key(self, tmp_path):
        db_path = tmp_path / "money.db"
        cfg = cs.load_tax(db_path)
        cfg.spouse.w2_months = 7
        cs.save_tax(db_path, cfg)
        assert "spouse.w2.months" in _tax_settings(db_path)
        cfg.spouse.w2_months = 12
        cs.save_tax(db_path, cfg)
        assert "spouse.w2.months" not in _tax_settings(db_path)

    def test_social_security_wages_of_zero_are_a_value(self, tmp_path):
        # A W-2 exempt from Social Security: 0 is not "same as wages".
        db_path = tmp_path / "money.db"
        cfg = cs.load_tax(db_path)
        cfg.you = EarnerInputs(wages=50_000, ss_wages=0)
        cs.save_tax(db_path, cfg)
        assert cs.load_tax(db_path).you.ss_wages == 0
        cfg.you.ss_wages = None
        cs.save_tax(db_path, cfg)
        assert "w2.ss_wages" not in _tax_settings(db_path)
        assert cs.load_tax(db_path).you.ss_wages is None

    def test_there_is_no_key_for_your_se_income(self, tmp_path):
        # Yours is the ledger's, never stored.
        db_path = tmp_path / "money.db"
        cfg = cs.load_tax(db_path)
        cfg.you.se_income_ytd = 40_000
        cs.save_tax(db_path, cfg)
        assert not any("se" in key.split(".") for key in _tax_settings(db_path))
        assert cs.load_tax(db_path).you.se_income_ytd == 0

    def test_toml_w2_is_yours(self):
        cfg = cs.tax_config_from_toml_dict(tomli.loads(TAX_TOML))
        assert cfg.you.wages == 80_000
        assert cfg.you.federal_withholding == 12_000
        assert cfg.spouse == EarnerInputs()
        assert cs.tax_to_toml_dict(cfg)["tax"]["w2"] == {
            "income": 80000, "federal_withholding": 12000, "state_withholding": 4000,
        }

    def test_toml_carries_the_spouse_and_box_3(self):
        cfg = cs.tax_config_from_toml_dict(tomli.loads(
            TAX_TOML.replace("[tax.w2]\n", "[tax.w2]\nss_wages = 0\nmonths = 7\n")
            + "[tax.spouse.w2]\nincome = 60000\nmonths = 9\n"
            + "[tax.spouse.se]\nincome_ytd = -2000\n",
        ))
        assert cfg.you == EarnerInputs(
            wages=80_000, ss_wages=0, federal_withholding=12_000,
            state_withholding=4_000, w2_months=7,
        )
        assert cfg.spouse == EarnerInputs(wages=60_000, w2_months=9, se_income_ytd=-2_000)
        tax = cs.tax_to_toml_dict(cfg)["tax"]
        assert tax["w2"]["ss_wages"] == 0 and tax["w2"]["months"] == 7
        assert tax["spouse"] == {
            "w2": {"income": 60_000, "months": 9}, "se": {"income_ytd": -2_000},
        }
        assert cs.tax_config_from_toml_dict({"tax": tax}).spouse == cfg.spouse

    def test_checked_toml_refuses_a_section_that_is_not_a_table(self):
        with pytest.raises(ValueError, match="tax.spouse.w2"):
            cs.checked_tax_config_from_toml({"tax": {"spouse": {"w2": 5}}})


class TestUpdateTaxInputs:
    """The taxes page's writer touches only the keys it is given."""

    def _seeded(self, tmp_path):
        db_path = tmp_path / "money.db"
        cfg = cs.tax_config_from_toml_dict(tomli.loads(TAX_TOML))
        cs.save_tax(db_path, cfg, write_overrides=True)
        cs.upsert_tax_schedule(db_path, 2026, "federal", "single", standard_deduction=15_000)
        return db_path

    def test_writes_only_the_given_fields(self, tmp_path):
        db_path = self._seeded(tmp_path)
        before = _tax_settings(db_path)
        patterns = cs.list_tax_patterns(db_path)
        schedules = cs.list_tax_schedules(db_path)

        cs.update_tax_inputs(
            db_path,
            you={"ss_wages": 70_000},
            spouse={"wages": 40_000, "w2_months": 6, "se_income_ytd": 9_000},
            state_estimated_paid=2_000,
        )

        after = _tax_settings(db_path)
        changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
        assert changed == {
            "w2.ss_wages", "spouse.w2.income", "spouse.w2.months",
            "spouse.se.income_ytd", "estimated_payments.state",
        }
        loaded = cs.load_tax(db_path)
        assert loaded.you.wages == 80_000
        assert loaded.you.ss_wages == 70_000
        assert loaded.spouse == EarnerInputs(wages=40_000, w2_months=6, se_income_ytd=9_000)
        assert loaded.state_estimated_paid == 2_000
        assert loaded.federal_estimated_paid == 5_000
        assert cs.list_tax_patterns(db_path) == patterns
        assert cs.list_tax_schedules(db_path) == schedules

    def test_defaults_delete_and_none_means_same_as_wages(self, tmp_path):
        db_path = self._seeded(tmp_path)
        cs.update_tax_inputs(db_path, you={"ss_wages": 0, "w2_months": 5})
        assert cs.load_tax(db_path).you.ss_wages == 0
        cs.update_tax_inputs(db_path, you={"ss_wages": None, "w2_months": 12, "wages": 0})
        settings = _tax_settings(db_path)
        assert not {"w2.ss_wages", "w2.months", "w2.income"} & set(settings)
        assert cs.load_tax(db_path).you == EarnerInputs(
            federal_withholding=12_000, state_withholding=4_000,
        )

    @pytest.mark.parametrize("kwargs, match", [
        ({"you": {"se_income_ytd": 1}}, "se_income_ytd"),
        ({"spouse": {"salary": 1}}, "salary"),
        ({"spouse": {"w2_months": 0}}, "spouse.w2_months"),
        ({"spouse": {"w2_months": 13}}, "spouse.w2_months"),
        ({"you": {"w2_months": 6.5}}, "you.w2_months"),
        ({"you": {"w2_months": True}}, "you.w2_months"),
        ({"you": {"w2_months": None}}, "you.w2_months"),
        ({"you": {"ss_wages": -1}}, "you.ss_wages"),
        ({"spouse": {"wages": float("inf")}}, "spouse.wages"),
        ({"spouse": {"se_income_ytd": "100"}}, "spouse.se_income_ytd"),
        ({"you": [1]}, "you"),
        ({"federal_estimated_paid": float("nan")}, "federal_estimated_paid"),
    ])
    def test_refuses_and_writes_nothing(self, tmp_path, kwargs, match):
        db_path = self._seeded(tmp_path)
        before = _tax_settings(db_path)
        # A valid field beside the bad one must not be written either.
        kwargs = {"state_estimated_paid": 1, **kwargs}
        with pytest.raises(ValueError, match=match):
            cs.update_tax_inputs(db_path, **kwargs)
        assert _tax_settings(db_path) == before

    def test_a_spouse_loss_is_a_value(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.update_tax_inputs(db_path, spouse={"se_income_ytd": -12_000})
        assert cs.load_tax(db_path).spouse.se_income_ytd == -12_000


class TestValidateEarnerAmounts:
    """`validate_tax_amounts` covers the nested earners for every writer."""

    def test_accepts_a_config_s_own_earners(self):
        cfg = cs.tax_config_from_toml_dict(tomli.loads(TAX_TOML))
        cs.validate_tax_amounts(vars(cfg))

    def test_refuses_a_bad_earner_on_a_config(self):
        cfg = cs.tax_config_from_toml_dict(tomli.loads(TAX_TOML))
        cfg.spouse.federal_withholding = float("nan")
        with pytest.raises(ValueError, match="spouse.federal_withholding"):
            cs.validate_tax_amounts(vars(cfg))

    def test_import_refuses_a_non_finite_w2(self):
        with pytest.raises(ValueError, match="you.wages"):
            cs.checked_tax_config_from_toml({"tax": {"w2": {"income": float("inf")}}})


class TestHasDataExcludesScalarRoundTrip:
    """Mulder P0: save→load→save of empty cfg must not flag DB-populated."""

    def test_tax_save_load_save_does_not_block_migration(self, tmp_path):
        db_path = tmp_path / "money.db"
        cfg = cs.load_tax(db_path)  # empty defaults
        cs.save_tax(db_path, cfg)
        # tax_settings now has filing_status + tax_year, but the section
        # should NOT be considered "populated" — collection tables are empty.
        assert cs.has_tax_data(db_path) is False
        # Once we add a real pattern, it does count as populated.
        cs.add_tax_pattern(db_path, "se_income", "Income:Real")
        assert cs.has_tax_data(db_path) is True

    def test_monarch_save_load_save_does_not_block_migration(self, tmp_path):
        db_path = tmp_path / "money.db"
        cfg = cs.load_monarch(db_path)  # empty defaults
        cs.save_monarch(db_path, cfg)
        # monarch_settings has the three sync defaults; not "populated".
        assert cs.has_monarch_data(db_path) is False
        cs.upsert_monarch_profile(db_path, "real", ledger="real")
        assert cs.has_monarch_data(db_path) is True


class TestReplaceTaxPatterns:
    """Mulder P1 #4: replace_tax_patterns helper used by routes."""

    def test_replace_per_kind(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.add_tax_pattern(db_path, "se_income", "Income:Old")
        cs.add_tax_pattern(db_path, "se_expense", "Expenses:Old")
        cs.replace_tax_patterns(db_path, {"se_income": ["Income:New"]})
        patterns = cs.list_tax_patterns(db_path)
        assert patterns["se_income"] == ["Income:New"]
        # se_expense untouched (not in the dict)
        assert patterns["se_expense"] == ["Expenses:Old"]

    def test_unknown_kind_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            cs.replace_tax_patterns(tmp_path / "money.db", {"bogus": ["x"]})


# =============================================================================
# Invoicing collection validation (money-config-editing spec, Stage 1)
#
# The invariants whose violation changes behaviour *silently* live in the
# store, not the route, so the CLI and the agent are held to them too.
# =============================================================================


class TestKeyValidation:
    def test_new_key_must_be_slug_shaped(self, tmp_path):
        db_path = tmp_path / "money.db"
        for bad in ("has space", "has.dot", "-leading", "", "a" * 65):
            with pytest.raises(ValueError, match="key"):
                cs.upsert_client(db_path, bad, name="X")

    def test_valid_keys_accepted(self, tmp_path):
        db_path = tmp_path / "money.db"
        for good in ("acme", "acme-corp", "acme_corp", "9to5", "a" * 64):
            cs.upsert_client(db_path, good, name="X")

    def test_existing_nonconforming_key_still_updatable(self, tmp_path):
        """A legacy key with a dot in it must stay editable.

        The rule exists so *new* keys stay TOML- and CLI-friendly; enforcing
        it on every write would lock a user out of their own data.
        """
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with cs._connect(db_path) as conn:
            conn.execute(
                "INSERT INTO invoicing_clients(key, name) VALUES (?, ?)",
                ("legacy.key", "Legacy"),
            )
        client, state = cs.upsert_client(db_path, "legacy.key", email="x@example.com")
        assert state == "updated"
        assert client.email == "x@example.com"

    def test_applies_to_companies_and_services(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="key"):
            cs.upsert_company(db_path, "bad key", name="X")
        with pytest.raises(ValueError, match="key"):
            cs.upsert_service(db_path, "bad key", display_name="X", rate=1)


class TestServiceValidation:
    def test_type_is_a_closed_set(self, tmp_path):
        db_path = tmp_path / "money.db"
        # "hourly" is the plausible typo: entry_line_item has no branch for it
        # and silently bills as hours.
        with pytest.raises(ValueError, match="type"):
            cs.upsert_service(db_path, "consulting", type="hourly")
        for good in ("hours", "days", "flat", "other"):
            cs.upsert_service(db_path, "consulting", type=good)

    def test_rate_must_be_a_finite_non_negative_number(self, tmp_path):
        db_path = tmp_path / "money.db"
        for bad in ("abc", -1, float("nan"), float("inf")):
            with pytest.raises(ValueError, match="rate"):
                cs.upsert_service(db_path, "consulting", rate=bad)
        cs.upsert_service(db_path, "consulting", rate="150.5")
        assert cs.load_invoicing(db_path).services["consulting"].rate == 150.5

    def test_income_account_shape(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="income_account"):
            cs.upsert_service(db_path, "consulting", income_account="income consulting")
        cs.upsert_service(db_path, "consulting", income_account="Income:Consulting")
        # Empty clears the field rather than failing the shape check.
        cs.upsert_service(db_path, "consulting", income_account="")

    def test_unknown_field_rejected(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="unknown"):
            cs.upsert_service(db_path, "consulting", rat=150)


class TestClientValidation:
    def test_schedule_is_a_closed_set(self, tmp_path):
        db_path = tmp_path / "money.db"
        # check_scheduled_invoices only acts on "monthly" — anything else is
        # accepted and then never fires.
        with pytest.raises(ValueError, match="schedule"):
            cs.upsert_client(db_path, "acme", schedule="weekly")
        for good in ("on-demand", "monthly"):
            cs.upsert_client(db_path, "acme", schedule=good)

    def test_schedule_day_range(self, tmp_path):
        db_path = tmp_path / "money.db"
        for bad in (0, 40, "x", 1.5):
            with pytest.raises(ValueError, match="schedule_day"):
                cs.upsert_client(db_path, "acme", schedule_day=bad)
        cs.upsert_client(db_path, "acme", schedule_day=15)

    def test_non_negative_day_counts(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="reminder_days"):
            cs.upsert_client(db_path, "acme", reminder_days=-1)
        with pytest.raises(ValueError, match="days_until_overdue"):
            cs.upsert_client(db_path, "acme", days_until_overdue=-1)
        cs.upsert_client(db_path, "acme", reminder_days=0, days_until_overdue=45)

    def test_terms_int_or_nonempty_string(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_client(db_path, "acme", terms=30)
        cs.upsert_client(db_path, "acme", terms="NET 15")
        with pytest.raises(ValueError, match="terms"):
            cs.upsert_client(db_path, "acme", terms=-5)
        with pytest.raises(ValueError, match="terms"):
            cs.upsert_client(db_path, "acme", terms="")

    def test_ar_account_shape(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="ar_account"):
            cs.upsert_client(db_path, "acme", ar_account="assets receivable")
        cs.upsert_client(db_path, "acme", ar_account="Assets:Accounts-Receivable")
        cs.upsert_client(db_path, "acme", ar_account="")

    def test_booleans_are_not_numbers(self, tmp_path):
        """JSON `true` is an int to Python and would sail into a day field."""
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="schedule_day"):
            cs.upsert_client(db_path, "acme", schedule_day=True)

    def test_unknown_field_rejected(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="unknown"):
            cs.upsert_client(db_path, "acme", nmae="Acme")


class TestCompanyValidation:
    def test_account_and_currency_shape(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="bank_account"):
            cs.upsert_company(db_path, "ochotona", bank_account="checking")
        with pytest.raises(ValueError, match="currency"):
            cs.upsert_company(db_path, "ochotona", currency="us dollars")
        cs.upsert_company(
            db_path, "ochotona",
            bank_account="Assets:Bank:Checking", currency="USD",
            ar_account="Assets:Accounts-Receivable",
        )

    def test_the_vat_account_is_an_account_and_round_trips(self, tmp_path):
        """ISSUE-1341: the account a VAT invoice's VAT is frozen into at issue."""
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="vat_account"):
            cs.upsert_company(db_path, "ochotona", vat_account="vat payable")
        comp, _ = cs.upsert_company(db_path, "ochotona", vat_account="Liabilities:Taxes:VAT")
        assert comp.vat_account == "Liabilities:Taxes:VAT"
        assert cs.load_invoicing(db_path).companies["ochotona"].vat_account == (
            "Liabilities:Taxes:VAT"
        )

    def test_multiline_text_fields_allowed(self, tmp_path):
        """Address and payment instructions are genuinely multi-line."""
        db_path = tmp_path / "money.db"
        comp, _ = cs.upsert_company(
            db_path, "ochotona", address="1 St\nCity", payment_instructions="Wire\nIBAN",
        )
        assert comp.address == "1 St\nCity"

    def test_unknown_field_rejected(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="unknown"):
            cs.upsert_company(db_path, "ochotona", nmae="X")


class TestValidationRejectsBeforeWriting:
    def test_failed_upsert_leaves_no_row(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError):
            cs.upsert_service(db_path, "consulting", type="hourly")
        assert "consulting" not in cs.load_invoicing(db_path).services


class TestClientKeyIsLowercase:
    """A mixed-case client key matches no work entry, so its work never bills.

    `add_work_entry` stores `client.lower()` and `build_line_items` looks the
    client up by the entry's (lowercased) key, so an `Acme` config key silently
    produces empty invoices. Only clients are constrained — `service` and
    `entity` are stored verbatim on the entry.
    """

    def test_mixed_case_client_key_refused_on_create(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="lowercase"):
            cs.upsert_client(db_path, "Acme", name="Acme Corp")
        assert "Acme" not in cs.load_invoicing(db_path).clients

    def test_lowercase_client_key_accepted(self, tmp_path):
        db_path = tmp_path / "money.db"
        client, state = cs.upsert_client(db_path, "acme", name="Acme Corp")
        assert (client.key, state) == ("acme", "created")

    def test_existing_mixed_case_client_stays_editable(self, tmp_path):
        """The rule fires on create only, so a legacy row can still be fixed."""
        db_path = tmp_path / "money.db"
        cs.upsert_company(db_path, "main")  # unrelated collection, still mixed-case ok
        cs.upsert_company(db_path, "Main")
        with cs._connect(db_path) as conn:
            conn.execute(
                "INSERT INTO invoicing_clients(key, name) VALUES (?, ?)", ("Legacy", "Legacy"),
            )
        client, _ = cs.upsert_client(db_path, "Legacy", name="Renamed")
        assert client.name == "Renamed"

    def test_entities_and_services_may_be_mixed_case(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_company(db_path, "MainCo", name="Main Co")
        cs.upsert_service(db_path, "DesignWork", display_name="Design")
        cfg = cs.load_invoicing(db_path)
        assert "MainCo" in cfg.companies
        assert "DesignWork" in cfg.services


class TestUnchangedFieldsAreGrandfathered:
    """A legacy row with one bad value has to stay editable.

    A form seeds every input from the stored value and sends the lot back, so
    validating a field the caller didn't change makes such a row permanently
    unsaveable — and the error names a field the user never touched.
    """

    def _legacy_service(self, db_path):
        cs.init_db(db_path)
        with cs._connect(db_path) as conn:
            conn.execute(
                "INSERT INTO invoicing_services(key, display_name, rate, type) "
                "VALUES (?, ?, ?, ?)", ("consulting", "Consulting", 150.0, "hourly"),
            )

    def test_resending_an_unchanged_bad_type_is_allowed(self, tmp_path):
        db_path = tmp_path / "money.db"
        self._legacy_service(db_path)
        svc, _ = cs.upsert_service(
            db_path, "consulting", display_name="Renamed", type="hourly", rate=150.0,
        )
        assert svc.display_name == "Renamed"
        assert svc.type == "hourly"

    def test_changing_a_bad_value_to_another_bad_one_is_refused(self, tmp_path):
        db_path = tmp_path / "money.db"
        self._legacy_service(db_path)
        with pytest.raises(ValueError, match="type"):
            cs.upsert_service(db_path, "consulting", type="weekly")

    def test_legacy_client_schedule_survives_a_rename(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with cs._connect(db_path) as conn:
            conn.execute(
                "INSERT INTO invoicing_clients(key, name, schedule) VALUES (?, ?, ?)",
                ("acme", "Acme", "weekly"),
            )
        client, _ = cs.upsert_client(db_path, "acme", name="Acme Corp", schedule="weekly")
        assert client.name == "Acme Corp"

    def test_legacy_account_survives_a_rename(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with cs._connect(db_path) as conn:
            conn.execute(
                "INSERT INTO invoicing_companies(key, name, ar_account) VALUES (?, ?, ?)",
                ("main", "Main", "assets:ar"),
            )
        comp, _ = cs.upsert_company(db_path, "main", name="Main Co", ar_account="assets:ar")
        assert comp.name == "Main Co"
        with pytest.raises(ValueError, match="ar_account"):
            cs.upsert_company(db_path, "main", ar_account="still:not valid")

    def test_a_new_record_gets_no_exemption(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="type"):
            cs.upsert_service(db_path, "new", type="hourly")


class TestTermsAsNumericString:
    """The column is TEXT and the loader coerces it back, so "-5" *is* -5."""

    def test_negative_numeric_string_refused(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="terms"):
            cs.upsert_client(db_path, "acme", terms="-5")

    def test_a_label_is_still_accepted(self, tmp_path):
        db_path = tmp_path / "money.db"
        client, _ = cs.upsert_client(db_path, "acme", terms="NET 15")
        assert client.terms == "NET 15"

    def test_a_non_negative_numeric_string_round_trips_as_int(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_client(db_path, "acme", terms="45")
        assert cs.load_invoicing(db_path).clients["acme"].terms == 45


class TestAccountShapeIsUnicodeAware:
    """Beancount's own account regex is Unicode; an ASCII-only check locks a
    non-English ledger out of the account it has been posting to."""

    @pytest.mark.parametrize("account", [
        "Assets:Forderungen:Müller",
        "Assets:Accounts-Receivable",
        "Income:Consulting",
        "Aktiva:Bank:Girokonto",
        "Assets:Bank:2024",
    ])
    def test_valid_accounts_accepted(self, tmp_path, account):
        db_path = tmp_path / f"{abs(hash(account))}.db"
        cs.upsert_company(db_path, "main", ar_account=account)

    @pytest.mark.parametrize("account", [
        "assets:ar",            # lowercase root
        "Assets",               # single component
        "Assets:Bank_Checking",  # underscore
        "Assets: Bank",         # space
    ])
    def test_invalid_accounts_refused(self, tmp_path, account):
        db_path = tmp_path / f"{abs(hash(account))}.db"
        with pytest.raises(ValueError, match="ar_account"):
            cs.upsert_company(db_path, "main", ar_account=account)

    def test_single_letter_commodity_accepted(self, tmp_path):
        db_path = tmp_path / "money.db"
        comp, _ = cs.upsert_company(db_path, "main", currency="X")
        assert comp.currency == "X"


class TestLogoStaysInsideTheWorkspace:
    """The logo is base64-embedded into the PDF, resolved as
    `accounting_path / logo` — pathlib lets an absolute operand escape."""

    @pytest.mark.parametrize("logo", ["/etc/passwd", "../../secrets.png", "~/private.png"])
    def test_escaping_paths_refused(self, tmp_path, logo):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="logo"):
            cs.upsert_company(db_path, "main", logo=logo)

    def test_relative_path_accepted(self, tmp_path):
        db_path = tmp_path / "money.db"
        comp, _ = cs.upsert_company(db_path, "main", logo="invoices/logo.png")
        assert comp.logo == "invoices/logo.png"


class TestCreateOnly:
    """The 409 is decided inside the write transaction, so two concurrent
    creates can't both pass a pre-check and have the second overwrite."""

    def test_create_only_refuses_an_existing_key(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_client(db_path, "acme", name="Acme")
        with pytest.raises(cs.KeyExistsError):
            cs.upsert_client(db_path, "acme", create_only=True, name="Other")
        assert cs.load_invoicing(db_path).clients["acme"].name == "Acme"

    def test_create_only_allows_a_fresh_key(self, tmp_path):
        db_path = tmp_path / "money.db"
        _, state = cs.upsert_service(db_path, "design", create_only=True, display_name="Design")
        assert state == "created"

    def test_key_exists_error_is_a_value_error(self, tmp_path):
        """So an `except ValueError` caller keeps behaving as before."""
        assert issubclass(cs.KeyExistsError, ValueError)


class TestSaveInvoicingSanitizes:
    """`save_invoicing` is the bulk path the migration and `config import` use.

    It bypassed the per-field validation entirely, so the exact values the
    granular ops exist to keep out could still land in the store.
    """

    def test_out_of_set_service_type_is_coerced(self, tmp_path, caplog):
        db_path = tmp_path / "money.db"
        cfg = InvoicingConfig(
            accounting_path="", invoice_output="", next_invoice_number=1,
            company=CompanyConfig(name="Main", key="main"),
            clients={}, services={
                "consulting": ServiceConfig(
                    key="consulting", display_name="Consulting", rate=150.0, type="hourly",
                ),
            },
        )
        with caplog.at_level("WARNING"):
            cs.save_invoicing(db_path, cfg)
        assert cs.load_invoicing(db_path).services["consulting"].type == "hours"
        assert "money_config_sanitized" in caplog.text

    def test_out_of_set_client_schedule_is_coerced(self, tmp_path):
        db_path = tmp_path / "money.db"
        cfg = InvoicingConfig(
            accounting_path="", invoice_output="", next_invoice_number=1,
            company=CompanyConfig(name="Main", key="main"),
            clients={
                "acme": ClientConfig(key="acme", name="Acme", schedule="weekly"),
            },
            services={},
        )
        cs.save_invoicing(db_path, cfg)
        assert cs.load_invoicing(db_path).clients["acme"].schedule == "on-demand"

    def test_a_conforming_config_is_untouched(self, tmp_path):
        db_path = tmp_path / "money.db"
        cfg = InvoicingConfig(
            accounting_path="", invoice_output="", next_invoice_number=1,
            company=CompanyConfig(name="Main", key="main"),
            clients={"acme": ClientConfig(key="acme", name="Acme", schedule="monthly")},
            services={
                "design": ServiceConfig(key="design", display_name="Design", rate=90.0,
                                        type="flat"),
            },
        )
        cs.save_invoicing(db_path, cfg)
        loaded = cs.load_invoicing(db_path)
        assert loaded.clients["acme"].schedule == "monthly"
        assert loaded.services["design"].type == "flat"


class TestInvoicingScalarShapes:
    def test_default_accounts_are_shape_checked(self):
        with pytest.raises(ValueError, match="default_ar_account"):
            cs.check_invoicing_scalars({"default_ar_account": "assets ar"})
        cs.check_invoicing_scalars({"default_ar_account": "Assets:Accounts-Receivable"})

    def test_currency_is_shape_checked(self):
        with pytest.raises(ValueError, match="currency"):
            cs.check_invoicing_scalars({"currency": "us dollars"})
        cs.check_invoicing_scalars({"currency": "EUR"})

    def test_blank_values_are_a_noop(self):
        cs.check_invoicing_scalars({"default_ar_account": "", "currency": ""})

    @pytest.mark.parametrize("value", ["/srv/elsewhere", "../elsewhere", "invoices/../../x"])
    def test_invoice_output_must_stay_inside_the_money_folder(self, value):
        """ISSUE-775: the web routes refuse such a value on read; refuse it on write."""
        with pytest.raises(ValueError, match="invoice_output"):
            cs.check_invoicing_scalars({"invoice_output": value})
        cs.check_invoicing_scalars({"invoice_output": "invoices/generated"})
        cs.check_invoicing_scalars({"invoice_output": ""})


class TestMonarchAccountsReachTheLedger:
    """Every config value naming an account the sync posts to is shape-checked.

    The map writers were guarded first, but they are not the only route: a
    profile's `default_account` is what `map_monarch_account` returns verbatim
    for an unmapped Monarch account, and `save_monarch` writes both the maps
    and the profile rows without going through the guarded wrappers.
    """

    def test_profile_create_rejects_unparseable_default_account(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with pytest.raises(ValueError, match="default_account"):
            cs.upsert_monarch_profile(
                db_path, "acme", ledger="acme",
                default_account="Assets:Bank (Checking)",
            )
        assert cs.list_monarch_profiles(db_path) == []

    def test_profile_create_rejects_unparseable_recategorize_account(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with pytest.raises(ValueError, match="recategorize_account"):
            cs.upsert_monarch_profile(
                db_path, "acme", ledger="acme",
                recategorize_account="Expenses:Personal Expense",
            )

    def test_profile_update_rejects_unparseable_default_account(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        cs.upsert_monarch_profile(
            db_path, "acme", ledger="acme",
            default_account="Assets:Bank:Checking",
        )
        with pytest.raises(ValueError, match="default_account"):
            cs.upsert_monarch_profile(
                db_path, "acme", default_account="Assets:Bank (Checking)",
            )
        row = cs.list_monarch_profiles(db_path)[0]
        assert row["default_account"] == "Assets:Bank:Checking"

    def test_profile_accepts_a_valid_account(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        _, state = cs.upsert_monarch_profile(
            db_path, "acme", ledger="acme",
            default_account="Assets:Bank:Checking",
            recategorize_account="Expenses:Personal-Expense",
        )
        assert state == "created"

    def _config(self, **kw) -> MonarchConfig:
        return MonarchConfig(
            credentials=MonarchCredentials(),
            sync=kw.pop("sync", MonarchSyncSettings()),
            accounts=kw.pop("accounts", {}),
            categories=kw.pop("categories", {}),
            tags=MonarchTagFilters(),
            profiles=kw.pop("profiles", []),
        )

    def test_save_rejects_unparseable_category_map_target(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        cfg = self._config(categories={
            "Internet Services (Reimbursed)":
                "Expenses:Uncategorized:InternetServices(Reimbursed)",
        })
        with pytest.raises(ValueError, match="category-map"):
            cs.save_monarch(db_path, cfg, replace_collections=True)
        assert cs.get_category_map(db_path, None) == {}

    def test_save_rejects_unparseable_account_map_target(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        cfg = self._config(accounts={"Visa": "Liabilities Visa"})
        with pytest.raises(ValueError, match="account-map"):
            cs.save_monarch(db_path, cfg, replace_collections=True)

    def test_save_rejects_unparseable_profile_default_account(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        cfg = self._config(profiles=[MonarchProfile(
            name="acme", ledger="acme",
            sync=MonarchSyncSettings(default_account="Assets:Bank (Checking)"),
            accounts={}, categories={}, tags=MonarchTagFilters(),
        )])
        with pytest.raises(ValueError, match="default_account"):
            cs.save_monarch(db_path, cfg, replace_collections=True)

    def test_save_accepts_a_valid_config(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        cfg = self._config(
            categories={"Internet Services (Reimbursed)": "Expenses:Internet-Services"},
            accounts={"Visa": "Liabilities:Visa-Fidelity"},
        )
        cs.save_monarch(db_path, cfg, replace_collections=True)
        assert cs.get_category_map(db_path, None) == {
            "Internet Services (Reimbursed)": "Expenses:Internet-Services",
        }

    def test_a_rejected_save_leaves_the_stored_config_alone(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        cs.save_monarch(
            db_path,
            self._config(categories={"Internet Services": "Expenses:Internet-Services"}),
            replace_collections=True,
        )
        bad = self._config(categories={"Fees": "Expenses:Fees (Bank)"})
        with pytest.raises(ValueError, match="category-map"):
            cs.save_monarch(db_path, bad, replace_collections=True)
        assert cs.get_category_map(db_path, None) == {
            "Internet Services": "Expenses:Internet-Services",
        }

    def test_the_global_sync_accounts_may_not_be_empty(self, tmp_path):
        """`""` means "inherit" on a profile row and means nothing on the global
        one, where `map_monarch_account` hands it to the ledger verbatim."""
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        for field in ("default_account", "recategorize_account"):
            cfg = self._config(sync=MonarchSyncSettings(**{field: ""}))
            with pytest.raises(ValueError, match=field):
                cs.save_monarch(db_path, cfg, replace_collections=True)
        assert cs.load_monarch(db_path).sync.default_account == "Assets:Bank:Checking"

    def test_an_empty_profile_account_still_inherits(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        cs.upsert_monarch_profile(db_path, "acme", ledger="acme", default_account="")
        profile = [
            p for p in cs.load_monarch(db_path).profiles if p.name == "acme"
        ][0]
        assert profile.sync.default_account == "Assets:Bank:Checking"

    def test_a_bad_stored_row_does_not_block_a_sync_settings_edit(self, tmp_path):
        """config_store.py's stated rule: only the fields a caller passes are
        checked, so an existing non-conforming row never becomes uneditable."""
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with cs._connect(db_path) as conn:
            cs._insert_rule_v2(conn, {
                "name": "", "source": "monarch-api", "priority": 200,
                "enabled": True, "origin": "user", "note": "",
                "conditions": [{"field": "category", "op": "iexact", "value": "Fees"}],
                "actions": [cs._v2_map_action("", "posting_account", "Expenses:Fees (Bank)")],
            })
        assert cs.get_category_map(db_path, None) == {"Fees": "Expenses:Fees (Bank)"}
        cs.set_monarch_sync(db_path, lookback_days=30)
        assert cs.load_monarch(db_path).sync.lookback_days == 30

    def test_the_sync_writer_checks_what_it_is_given(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with pytest.raises(ValueError, match="default_account"):
            cs.set_monarch_sync(db_path, default_account="Assets:Bank (Checking)")
        with pytest.raises(ValueError, match="default_account"):
            cs.set_monarch_sync(db_path, default_account="")
        cs.set_monarch_sync(db_path, default_account="Assets:Bank:Savings")
        assert cs.load_monarch(db_path).sync.default_account == "Assets:Bank:Savings"

    def test_a_global_map_row_counts_as_stored_monarch_config(self, tmp_path):
        """`has_monarch_data` stays profile-only: it also answers sync-monarch's
        "is there anything to sync". This is the migration's question."""
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        assert cs.has_monarch_config_rows(db_path) is False
        cs.set_category_map_entry(
            db_path, None, "Internet Services", "Expenses:Internet-Services",
        )
        assert cs.has_monarch_config_rows(db_path) is True
        assert cs.has_monarch_data(db_path) is False

    def test_an_invalid_account_raises_the_dedicated_type(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with pytest.raises(cs.InvalidAccountError):
            cs.set_category_map_entry(db_path, None, "Fees", "Expenses:Fees (Bank)")
        assert issubclass(cs.InvalidAccountError, ValueError)


# =============================================================================
# Transaction rules (spec: transaction-rules, Stage 2)
# =============================================================================


def legacy_db(
    db_path,
    *,
    accounts=None,
    categories=None,
    tags=None,
    profiles=(),
    keep_seed=False,
):
    """A money.db in the pre-rules shape: old tables populated, no sentinel.

    `init_db` runs the migration, so the only way to build the shape it
    migrates *from* is to create the schema, take the sentinel back off and
    write the old tables directly. `profiles` is a list of dicts with `name`,
    `ledger` and optional `accounts` / `categories` / `tags`. The file is then
    one this process has not initialised, as a pre-upgrade file would be.
    """
    cs.init_db(db_path)
    cs._INITIALISED.clear()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "DELETE FROM schema_meta WHERE key IN (?, ?)",
            (cs._RULES_MIGRATION_SENTINEL, cs._RULES_MIGRATION_NOTES),
        )
        _reset_v2(conn)
        conn.execute("DELETE FROM transaction_rules")
        if keep_seed:
            conn.execute(
                "DELETE FROM schema_meta WHERE key = ?", (cs._RULES_SEED_SENTINEL,),
            )
            write_v1_seed(conn)

        def write(pid, acc, cat, tg):
            for name, account in (acc or {}).items():
                conn.execute(
                    "INSERT OR REPLACE INTO monarch_account_map("
                    "profile_id, monarch_name, beancount_account) VALUES (?, ?, ?)",
                    (pid, name, account),
                )
            for category, account in (cat or {}).items():
                conn.execute(
                    "INSERT OR REPLACE INTO monarch_category_map("
                    "profile_id, monarch_category, beancount_account) "
                    "VALUES (?, ?, ?)",
                    (pid, category, account),
                )
            for kind, values in (tg or {}).items():
                for tag in values:
                    conn.execute(
                        "INSERT OR IGNORE INTO monarch_tag_filters("
                        "profile_id, kind, tag) VALUES (?, ?, ?)",
                        (pid, kind, tag),
                    )

        write(cs.GLOBAL_PROFILE_ID, accounts, categories, tags)
        for profile in profiles:
            cur = conn.execute(
                "INSERT INTO monarch_profiles(name, ledger) VALUES (?, ?)",
                (profile["name"], profile["ledger"]),
            )
            write(
                cur.lastrowid,
                profile.get("accounts"),
                profile.get("categories"),
                profile.get("tags"),
            )
        conn.commit()
    return db_path


def rule_rows(db_path, **filters):
    """Every rule v1 has a row for, in v1's shape, with the seeded tier dropped.

    The map views are v1-shaped rules over v2 (one condition, one `book` or
    `skip`), so the v1 tuple is still the clearest thing to assert on.
    """
    out = []
    for rule in cs.list_transaction_rules(db_path):
        view = rule_engine.rule_v2_as_v1_dict(rule) if "conditions" in rule else rule
        if view is not None and view["origin"] != "seed":
            out.append(view)
    for key, value in filters.items():
        out = [r for r in out if r[key] == value]
    return out


def rule_tuples(db_path, **filters):
    return [
        (r["ledger"], r["source"], r["field"], r["match_kind"], r["match_value"],
         r["action"], r["target"], r["priority"], r["origin"])
        for r in rule_rows(db_path, **filters)
    ]


def _config_with_categories(categories):
    """A bare `MonarchConfig` carrying one category map, for the legacy lookup."""
    return MonarchConfig(
        credentials=MonarchCredentials(),
        sync=MonarchSyncSettings(),
        accounts={}, categories=categories, tags=MonarchTagFilters(), profiles=[],
    )


def as_profile_config(cfg, profile):
    """One profile's effective view, as the config object the lookup takes."""
    return MonarchConfig(
        credentials=cfg.credentials,
        sync=profile.sync,
        accounts=profile.accounts,
        categories=profile.categories,
        tags=profile.tags,
        profiles=[],
    )


V2_RULE = {
    "source": "monarch-api",
    "conditions": [{"field": "category", "op": "iexact", "value": "Software"}],
    "actions": [{
        "type": "book", "ledger": "acme", "slot": "posting",
        "account": "Expenses:Business:Software",
    }],
}


def user_rules(db_path, **filters):
    return [
        r for r in cs.list_transaction_rules(db_path, **filters)
        if r["origin"] != "seed"
    ]


def _reset_v2(conn):
    """Take a money.db back to before the v2 migration ran.

    The v1 tables come back empty, as `init_db` creates them for a database
    still waiting on that migration.
    """
    conn.execute(
        "DELETE FROM schema_meta WHERE key IN (?, ?, ?, ?)",
        (cs._RULES_V2_MIGRATION_SENTINEL, cs._RULES_V2_MIGRATION_NOTES,
         cs._RULES_V2_HINTS_SENTINEL, cs._RULES_V2_HINTS_MARKED),
    )
    conn.execute("DELETE FROM transaction_rules_v2")
    conn.execute("DELETE FROM category_ledger_accounts")
    conn.execute("DELETE FROM money_categories")
    conn.execute("DELETE FROM sqlite_sequence WHERE name = 'transaction_rules_v2'")
    cs._create_legacy_rule_tables(conn)


def write_v1_seed(conn):
    """The rows the retired v1 seed wrote: the shipped map, at the seed tier."""
    from istota.money.core.transactions import MONARCH_CATEGORY_MAP

    now = "2026-01-01T00:00:00"
    for category, account in MONARCH_CATEGORY_MAP.items():
        conn.execute(
            "INSERT OR IGNORE INTO transaction_rules("
            "ledger, source, field, match_kind, match_value, action, target, "
            "priority, enabled, origin, note, created_at, updated_at"
            ") VALUES ('', '', 'category', 'iexact', ?, 'posting_account', ?, "
            "?, 1, 'seed', '', ?, ?)",
            (category, account, cs._SEED_PRIORITY, now, now),
        )
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
        (cs._RULES_SEED_SENTINEL, now),
    )


def v1_rule_row(**overrides):
    row = {
        "ledger": "acme", "source": "monarch-api", "field": "category",
        "match_kind": "iexact", "match_value": "Software",
        "action": "posting_account", "target": "Expenses:Business:Software",
        "priority": 100, "enabled": 1, "origin": "user", "note": "",
    }
    row.update(overrides)
    return row


def v1_rules_db(db_path, rows=(), *, seed=False, sequence=None):
    """A money.db whose v1 rules are in force and whose v2 migration has not run.

    The file is then one this process has not initialised, so the next
    accessor runs the v2 migration over exactly these rows.
    """
    cs.init_db(db_path)
    cs._INITIALISED.clear()
    with sqlite3.connect(db_path) as conn:
        _reset_v2(conn)
        conn.execute("DELETE FROM transaction_rules")
        conn.execute(
            "DELETE FROM schema_meta WHERE key = ?", (cs._RULES_SEED_SENTINEL,),
        )
        if seed:
            write_v1_seed(conn)
        for row in rows:
            columns = list(row) + ["created_at", "updated_at"]
            conn.execute(
                f"INSERT INTO transaction_rules({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                [*row.values(), "2026-01-01T00:00:00", "2026-01-02T00:00:00"],
            )
        if sequence is not None:
            conn.execute(
                "UPDATE sqlite_sequence SET seq = ? WHERE name = 'transaction_rules'",
                (sequence,),
            )
        conn.commit()
    return db_path


class TestTransactionRuleCrud:
    def test_create_read_update_delete(self, tmp_path):
        db_path = tmp_path / "money.db"
        created = cs.create_transaction_rule(db_path, name="Software", **V2_RULE)
        assert created["id"] > 0
        assert created["origin"] == "user"
        assert created["name"] == "Software"
        assert created["priority"] == 100
        assert created["enabled"] is True
        assert created["conditions"] == V2_RULE["conditions"]
        assert created["actions"] == V2_RULE["actions"]
        assert created["created_at"] and created["updated_at"]
        assert cs.get_transaction_rule(db_path, created["id"]) == created

        # A PUT replaces the whole rule: the omitted name is cleared.
        updated = cs.update_transaction_rule(
            db_path, created["id"], **{**V2_RULE, "priority": 42},
        )
        assert updated["priority"] == 42
        assert updated["name"] == ""
        assert updated["origin"] == "user"

        assert cs.delete_transaction_rule(db_path, created["id"]) is True
        assert cs.delete_transaction_rule(db_path, created["id"]) is False
        assert cs.get_transaction_rule(db_path, created["id"]) is None

    def test_an_unknown_id_reads_as_absent_rather_than_raising(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        assert cs.get_transaction_rule(db_path, 9999) is None
        assert cs.update_transaction_rule(db_path, 9999, **V2_RULE) is None
        assert cs.delete_transaction_rule(db_path, 9999) is False

    def test_the_same_conditions_twice_are_refused_naming_the_rule(self, tmp_path):
        db_path = tmp_path / "money.db"
        first = cs.create_transaction_rule(db_path, **V2_RULE)
        with pytest.raises(ValueError) as exc:
            cs.create_transaction_rule(db_path, **{
                **V2_RULE, "actions": [{"type": "rename", "payee": "Vendor"}],
            })
        message = str(exc.value)
        assert f"(id {first['id']})" in message
        assert "add the action there" in message
        assert exc.value.field == "conditions"
        # The message reaches an HTTP response and a Talk room; the condition
        # value is the user's own financial data and stays out of it.
        assert "Software" not in message
        assert len(user_rules(db_path)) == 1

    def test_the_key_ignores_condition_order_and_respects_the_source(self, tmp_path):
        db_path = tmp_path / "money.db"
        two = [
            {"field": "payee", "op": "contains", "value": "Git"},
            {"field": "amount", "op": "gt", "value": "5"},
        ]
        first = cs.create_transaction_rule(db_path, **{**V2_RULE, "conditions": two})
        with pytest.raises(ValueError, match=f"id {first['id']}"):
            cs.create_transaction_rule(
                db_path, **{**V2_RULE, "conditions": list(reversed(two))},
            )
        other = cs.create_transaction_rule(
            db_path, **{**V2_RULE, "conditions": two, "source": "monarch-csv"},
        )
        assert other["id"] != first["id"]

    def test_an_update_keeping_its_own_key_succeeds_beside_a_migrated_twin(
        self, tmp_path,
    ):
        """Migration keeps rules that share a key and differ in ledger.

        Both stay editable: only an update that moves a rule onto another
        rule's key is refused.
        """
        db_path = v1_rules_db(tmp_path / "money.db", [
            v1_rule_row(ledger=""),
            v1_rule_row(ledger="acme", target="Expenses:Acme:Software"),
        ])
        first, second = user_rules(db_path)
        assert cs.update_transaction_rule(
            db_path, first["id"], **{**V2_RULE, "actions": first["actions"], "priority": 7},
        )["priority"] == 7
        assert cs.update_transaction_rule(
            db_path, second["id"], **{**V2_RULE, "actions": second["actions"]},
        ) is not None

    def test_an_update_onto_another_rules_key_is_refused(self, tmp_path):
        db_path = tmp_path / "money.db"
        first = cs.create_transaction_rule(db_path, **V2_RULE)
        consulting = [{"field": "category", "op": "iexact", "value": "Consulting"}]
        second = cs.create_transaction_rule(
            db_path, **{**V2_RULE, "conditions": consulting},
        )
        with pytest.raises(ValueError, match=f"id {first['id']}"):
            cs.update_transaction_rule(db_path, second["id"], **V2_RULE)

    def test_unknown_fields_are_refused_on_both_write_paths(self, tmp_path):
        db_path = tmp_path / "money.db"
        rule = cs.create_transaction_rule(db_path, **V2_RULE)
        with pytest.raises(ValueError, match="unknown rule field"):
            cs.create_transaction_rule(db_path, **{**V2_RULE, "colour": "red"})
        with pytest.raises(ValueError, match="unknown rule field"):
            cs.update_transaction_rule(db_path, rule["id"], colour="red", **V2_RULE)

    def test_the_seed_origin_is_the_stores_own(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="reserved"):
            cs.create_transaction_rule(db_path, origin="seed", **V2_RULE)
        seed = next(r for r in cs.list_transaction_rules(db_path) if r["origin"] == "seed")
        edited = cs.update_transaction_rule(
            db_path, seed["id"],
            conditions=seed["conditions"], actions=seed["actions"], priority=800,
        )
        assert edited["origin"] == "user"
        assert edited["priority"] == 800

    def test_a_category_action_must_name_a_category(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError) as exc:
            cs.create_transaction_rule(db_path, **{
                **V2_RULE, "actions": [{"type": "category", "category_id": 99999}],
            })
        assert exc.value.field == "actions[0].category_id"

    def test_a_tag_a_rule_adds_gets_a_row(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.create_transaction_rule(db_path, **{
            **V2_RULE, "actions": [{"type": "tags", "add": ["Travel"]}],
        })
        travel = next(t for t in cs.list_tags(db_path) if t["name"] == "travel")
        assert travel["origin"] == "user"
        assert travel["rule_count"] == 1

    def test_nothing_is_written_when_validation_fails(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError):
            cs.create_transaction_rule(db_path, **{**V2_RULE, "enabled": "false"})
        with pytest.raises(cs.InvalidAccountError):
            cs.create_transaction_rule(db_path, **{
                **V2_RULE,
                "actions": [{**V2_RULE["actions"][0], "account": "Expenses:Fees (Bank)"}],
            })
        assert user_rules(db_path) == []


class TestTransactionRuleListing:
    def test_it_is_in_evaluation_order(self, tmp_path):
        db_path = tmp_path / "money.db"
        late = cs.create_transaction_rule(db_path, **{**V2_RULE, "priority": 200})
        early = cs.create_transaction_rule(db_path, **{
            **V2_RULE, "priority": 50,
            "conditions": [{"field": "payee", "op": "contains", "value": "Cafe"}],
        })
        assert [r["id"] for r in user_rules(db_path)] == [early["id"], late["id"]]

    def test_source_origin_and_disabled_filters(self, tmp_path):
        db_path = tmp_path / "money.db"
        api = cs.create_transaction_rule(db_path, **V2_RULE)
        off = cs.create_transaction_rule(db_path, **{
            **V2_RULE, "source": "monarch-csv", "enabled": False,
        })
        assert [r["id"] for r in user_rules(db_path, source="monarch-api")] == [api["id"]]
        assert off["id"] not in [
            r["id"] for r in cs.list_transaction_rules(db_path, include_disabled=False)
        ]
        seeds = cs.list_transaction_rules(db_path, origin="seed")
        assert seeds and {r["origin"] for r in seeds} == {"seed"}

    def test_the_search_reads_names_values_and_targets(self, tmp_path):
        db_path = tmp_path / "money.db"
        category = cs.create_category(
            db_path, name="Hosting", group_name="Business", kind="expense",
            account="Expenses:Business:Hosting",
        )
        rule = cs.create_transaction_rule(db_path, **{
            **V2_RULE, "name": "Servers",
            "conditions": [{"field": "payee", "op": "contains", "value": "DIGITALOCEAN"}],
            "actions": [
                {"type": "category", "category_id": category["id"]},
                {"type": "rename", "payee": "Droplet Co"},
            ],
        })
        for query in ("servers", "digitalocean", "hosting", "droplet"):
            assert [r["id"] for r in user_rules(db_path, q=query)] == [rule["id"]], query
        assert user_rules(db_path, q="nothing-like-it") == []

    def test_the_search_reads_split_part_tags_and_categories(self, tmp_path):
        db_path = tmp_path / "money.db"
        category = cs.create_category(
            db_path, name="Hosting", group_name="Business", kind="expense",
            account="Expenses:Business:Hosting",
        )
        rule = cs.create_transaction_rule(db_path, **{
            **V2_RULE, "name": "Phone bill",
            "actions": [{"type": "split", "parts": [
                {"percent": "50", "tags": ["studio-work"]},
                {"rest": True, "category_id": category["id"]},
            ]}],
        })
        for query in ("studio-work", "hosting"):
            assert [r["id"] for r in user_rules(db_path, q=query)] == [rule["id"]], query

    def test_load_rules_for_run_is_the_enabled_rules_for_a_source_in_order(
        self, tmp_path,
    ):
        db_path = tmp_path / "money.db"
        anywhere = cs.create_transaction_rule(db_path, **{
            **V2_RULE, "source": "", "priority": 10,
            "conditions": [{"field": "payee", "op": "contains", "value": "Any"}],
        })
        here = cs.create_transaction_rule(db_path, **V2_RULE)
        cs.create_transaction_rule(db_path, **{**V2_RULE, "source": "monarch-csv"})
        cs.create_transaction_rule(db_path, **{
            **V2_RULE, "enabled": False,
            "conditions": [{"field": "payee", "op": "contains", "value": "Off"}],
        })
        loaded = cs.load_rules_for_run(db_path, "monarch-api")
        assert all(isinstance(r, rule_engine.RuleV2) for r in loaded)
        user = [r.id for r in loaded if r.origin != "seed"]
        assert user == [anywhere["id"], here["id"]]
        assert loaded == sorted(loaded, key=rule_engine.sort_key)
        assert loaded[0].conditions[0] == rule_engine.Condition("payee", "contains", "Any")


class TestTransactionRuleSeed:
    def test_a_fresh_database_seeds_categories_and_category_rules(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        categories = {c["id"]: c for c in cs.list_categories(db_path)}
        # The Fidelity seed adds the accounts the Monarch map lacks.
        accounts = {c["account"] for c in categories.values()}
        assert accounts == (
            set(MONARCH_CATEGORY_MAP.values())
            | {p["account"] for p in cs.fidelity_category_pairs()}
        )
        assert {c["origin"] for c in categories.values()} == {"seed"}
        seeded = cs.list_transaction_rules(db_path, origin="seed", source="")
        assert len(seeded) == len(MONARCH_CATEGORY_MAP)
        for rule in seeded:
            (condition,) = rule["conditions"]
            (action,) = rule["actions"]
            assert condition["field"] == "category" and condition["op"] == "iexact"
            assert action["type"] == "category"
            assert categories[action["category_id"]]["account"] == (
                MONARCH_CATEGORY_MAP[condition["value"]]
            )
            assert (rule["priority"], rule["source"]) == (900, "")
        assert cs.get_meta(db_path, cs._RULES_SEED_SENTINEL) is None
        with cs._connect(db_path) as conn:
            assert not cs._has_table(conn, "transaction_rules")

    def test_the_business_tag_is_seeded_and_a_deleted_one_stays_deleted(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        business = next(t for t in cs.list_tags(db_path) if t["name"] == "business")
        assert business["description"] == ""
        assert cs.delete_tag(db_path, business["id"]) is True
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        assert "business" not in [t["name"] for t in cs.list_tags(db_path)]

    def test_an_edited_seed_rule_becomes_the_users(self, tmp_path):
        """A seed rule's rows are `seed`, which the model pass may replace, so
        an edit the user made would be overridden unless the rule is theirs."""
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        rule = cs.list_transaction_rules(db_path, origin="seed", source="")[0]
        other = next(
            c for c in cs.list_categories(db_path)
            if c["id"] != rule["actions"][0]["category_id"]
        )
        updated = cs.update_transaction_rule(
            db_path, rule["id"], source=rule["source"], priority=rule["priority"],
            conditions=rule["conditions"],
            actions=[{"type": "category", "category_id": other["id"]}],
        )
        assert updated["origin"] == "user"
        assert cs.get_transaction_rule(db_path, rule["id"])["origin"] == "user"

    def test_a_deleted_seed_rule_stays_deleted(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        victim = cs.list_transaction_rules(db_path, origin="seed")[0]
        assert cs.delete_transaction_rule(db_path, victim["id"]) is True
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        assert victim["id"] not in [
            r["id"] for r in cs.list_transaction_rules(db_path, origin="seed")
        ]

    def test_the_seed_is_invisible_to_the_dict_views(self, tmp_path):
        """The shipped map was a module constant and was never in any of these
        dicts. `map_monarch_category` still carries it as the fallback tier, so
        surfacing it here would double it into every export."""
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        assert cs.get_category_map(db_path, None) == {}
        assert cs.load_monarch(db_path).categories == {}
        assert cs.has_monarch_config_rows(db_path) is False


class TestHintRules:
    """A rule the model may overrule: `hint`, set by the caller, implied by `seed`."""

    def _rule(self, db_path, **fields):
        return cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "description", "op": "contains", "value": "ACME"}],
            actions=[{"type": "rename", "payee": "Acme"}], **fields,
        )

    def test_a_rule_is_firm_unless_it_says_otherwise(self, tmp_path):
        db_path = tmp_path / "money.db"
        assert self._rule(db_path)["hint"] is False

    def test_hint_is_stored_listed_and_updated(self, tmp_path):
        db_path = tmp_path / "money.db"
        rule = self._rule(db_path, hint=True)
        assert rule["hint"] is True
        listed = next(r for r in cs.list_transaction_rules(db_path) if r["id"] == rule["id"])
        assert listed["hint"] is True
        fields = {k: rule[k] for k in rule_engine.RULE_V2_FIELDS if k != "origin"}
        updated = cs.update_transaction_rule(db_path, rule["id"], **{**fields, "hint": False})
        assert updated["hint"] is False

    def test_hint_must_be_a_boolean(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError) as exc:
            self._rule(db_path, hint="yes")
        assert exc.value.field == "hint"

    def test_a_shipped_rule_is_a_hint(self, tmp_path):
        db_path = tmp_path / "money.db"
        seeded = cs.list_transaction_rules(db_path, origin="seed")
        assert seeded and all(r["hint"] for r in seeded)

    def test_hint_rule_ids_names_seeds_and_hints(self, tmp_path):
        db_path = tmp_path / "money.db"
        hint = self._rule(db_path, hint=True)
        firm = cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "payee", "op": "iexact", "value": "Acme"}],
            actions=[{"type": "notes", "notes": "x"}],
        )
        ids = cs.hint_rule_ids(db_path)
        assert hint["id"] in ids and firm["id"] not in ids
        assert {r["id"] for r in cs.list_transaction_rules(db_path, origin="seed")} <= ids

    def test_the_engine_reads_hint_from_a_stored_rule(self, tmp_path):
        db_path = tmp_path / "money.db"
        rule = self._rule(db_path, hint=True)
        loaded = cs.load_rules_for_run(db_path, "monarch-api")
        engine = next(r for r in loaded if r.id == rule["id"])
        assert rule_engine.is_hint(engine)


class TestSourceCategoryHintMigration:
    """Rules keyed only on the source's category become hints, once."""

    def test_source_category_rules_become_hints_and_the_rest_stay_firm(self, tmp_path):
        db_path = v1_rules_db(tmp_path / "money.db", [
            v1_rule_row(id=5),
            v1_rule_row(id=7, field="account", match_value="Card",
                        action="contra_account", target="Liabilities:Card"),
            v1_rule_row(id=9, ledger="", source="", field="tag", match_value="Personal",
                        action="skip", target="", priority=50),
            v1_rule_row(id=11, field="payee", match_value="Acme"),
        ])
        hints = {r["id"]: r["hint"] for r in cs.list_transaction_rules(db_path)}
        assert hints[5] is True
        assert (hints[7], hints[9], hints[11]) == (False, False, False)
        assert json.loads(cs.get_meta(db_path, cs._RULES_V2_HINTS_MARKED)) == [5]
        assert cs.get_meta(db_path, cs._RULES_V2_HINTS_SENTINEL)

    def test_a_category_and_subcategory_rule_is_a_hint_and_a_mixed_one_is_not(
        self, tmp_path,
    ):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        both = cs.create_transaction_rule(
            db_path, source="fidelity-fullview-csv",
            conditions=[{"field": "category", "op": "iexact", "value": "Food"},
                        {"field": "subcategory", "op": "iexact", "value": "Coffee"},
                        {"field": "type", "op": "iexact", "value": "EXPENSE"}],
            actions=[{"type": "notes", "notes": "x"}],
        )
        mixed = cs.create_transaction_rule(
            db_path, source="fidelity-fullview-csv",
            conditions=[{"field": "category", "op": "iexact", "value": "Food"},
                        {"field": "amount", "op": "gt", "value": "100"}],
            actions=[{"type": "notes", "notes": "y"}],
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute("DELETE FROM schema_meta WHERE key = ?", (cs._RULES_V2_HINTS_SENTINEL,))
            conn.commit()
        cs._INITIALISED.clear()
        hints = {r["id"]: r["hint"] for r in cs.list_transaction_rules(db_path)}
        assert (hints[both["id"]], hints[mixed["id"]]) == (True, False)

    def test_it_runs_once(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        later = cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "category", "op": "iexact", "value": "Shopping"}],
            actions=[{"type": "notes", "notes": "x"}],
        )
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        assert cs.get_transaction_rule(db_path, later["id"])["hint"] is False

    def test_it_changes_no_stored_transaction(self, tmp_path):
        from istota.money.db import get_db, init_db

        db_path = v1_rules_db(tmp_path / "money.db", [v1_rule_row(id=5)])
        init_db(db_path)
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO money_import_batches(source, filename, sha256, state, created_at)"
                " VALUES ('monarch-api', 'x', 'y', 'committed', '2026-01-01')",
            )
            conn.execute(
                "INSERT INTO money_transactions(batch_id, source, source_account, txn_date,"
                " amount, description, fingerprint, occurrence, class_method, rule_ids_json,"
                " created_at, updated_at) VALUES (1, 'monarch-api', 'a', '2026-01-01',"
                " '-1.00', 'd', 'f', 1, 'rule', '[5]', 't', 't')",
            )
            before = [dict(r) for r in conn.execute("SELECT * FROM money_transactions")]
        cs.list_transaction_rules(db_path)
        with get_db(db_path) as conn:
            after = [dict(r) for r in conn.execute("SELECT * FROM money_transactions")]
        assert cs.get_transaction_rule(db_path, 5)["hint"] is True
        assert after == before


class TestTransactionRuleV2Migration:
    def test_each_v1_shape_becomes_one_rule_keeping_its_id(self, tmp_path):
        db_path = v1_rules_db(tmp_path / "money.db", [
            v1_rule_row(id=5, ledger="Acme", priority=60, note="kept"),
            v1_rule_row(id=7, field="account", match_value="Card",
                        action="contra_account", target="Liabilities:Card"),
            v1_rule_row(id=9, ledger="", source="", field="tag", match_value="Personal",
                        action="skip", target="", priority=50),
            v1_rule_row(id=11, ledger="acme", field="tag", match_value="Biz",
                        action="skip", target="", enabled=0, origin="migrated"),
        ])
        posting = cs.get_transaction_rule(db_path, 5)
        assert posting["conditions"] == [
            {"field": "category", "op": "iexact", "value": "Software"},
        ]
        assert posting["actions"] == [{
            "type": "book", "ledger": "acme", "slot": "posting",
            "account": "Expenses:Business:Software",
        }]
        assert (posting["priority"], posting["note"], posting["name"]) == (60, "kept", "")
        assert posting["source"] == "monarch-api"
        assert posting["created_at"] == "2026-01-01T00:00:00"
        assert cs.get_transaction_rule(db_path, 7)["actions"] == [{
            "type": "book", "ledger": "acme", "slot": "contra",
            "account": "Liabilities:Card",
        }]
        assert cs.get_transaction_rule(db_path, 9)["actions"] == [
            {"type": "skip", "ledger": ""},
        ]
        ledger_skip = cs.get_transaction_rule(db_path, 11)
        assert ledger_skip["actions"] == [{"type": "skip", "ledger": "acme"}]
        assert ledger_skip["enabled"] is False
        assert ledger_skip["origin"] == "migrated"
        assert cs.get_meta(db_path, cs._RULES_V2_MIGRATION_SENTINEL)

    def test_seeds_become_categories_and_category_rules(self, tmp_path):
        db_path = v1_rules_db(tmp_path / "money.db", seed=True)
        with sqlite3.connect(db_path) as conn:
            v1_ids = {
                value: rid for rid, value in conn.execute(
                    "SELECT id, match_value FROM transaction_rules WHERE origin = 'seed'",
                )
            }
        categories = {c["id"]: c for c in cs.list_categories(db_path)}
        assert len(categories) == len(set(MONARCH_CATEGORY_MAP.values()))
        seeded = cs.list_transaction_rules(db_path, origin="seed")
        assert len(seeded) == len(MONARCH_CATEGORY_MAP)
        for rule in seeded:
            value = rule["conditions"][0]["value"]
            assert rule["id"] == v1_ids[value]
            category = categories[rule["actions"][0]["category_id"]]
            assert category["account"] == MONARCH_CATEGORY_MAP[value]
            assert category["origin"] == "seed"
        groceries = next(
            c for c in categories.values() if c["account"] == "Expenses:Food:Groceries"
        )
        assert (groceries["group_name"], groceries["name"], groceries["kind"]) == (
            "Food", "Groceries", "expense",
        )

    def test_a_seed_deleted_in_v1_produces_nothing(self, tmp_path):
        db_path = tmp_path / "money.db"
        v1_rules_db(db_path, seed=True)
        counts = {}
        for account in MONARCH_CATEGORY_MAP.values():
            counts[account] = counts.get(account, 0) + 1
        victim = next(k for k, a in MONARCH_CATEGORY_MAP.items() if counts[a] == 1)
        cs._INITIALISED.clear()
        with sqlite3.connect(db_path) as conn:
            _reset_v2(conn)
            conn.execute(
                "DELETE FROM transaction_rules WHERE origin = 'seed' AND match_value = ?",
                (victim,),
            )
            conn.commit()
        values = [
            r["conditions"][0]["value"]
            for r in cs.list_transaction_rules(db_path, origin="seed")
        ]
        assert victim not in values
        assert MONARCH_CATEGORY_MAP[victim] not in [
            c["account"] for c in cs.list_categories(db_path)
        ]

    def test_a_seed_edited_in_v1_keeps_its_booking_rather_than_its_category(self, tmp_path):
        """v1 let a seed row's action and ledger be edited; only the shipped
        shape becomes a category rule, which books in every ledger."""
        db_path = tmp_path / "money.db"
        v1_rules_db(db_path, seed=True)
        counts = {}
        for account in MONARCH_CATEGORY_MAP.values():
            counts[account] = counts.get(account, 0) + 1
        edited = next(k for k, a in MONARCH_CATEGORY_MAP.items() if counts[a] == 1)
        cs._INITIALISED.clear()
        with sqlite3.connect(db_path) as conn:
            _reset_v2(conn)
            rule_id = conn.execute(
                "SELECT id FROM transaction_rules WHERE origin = 'seed' AND match_value = ?",
                (edited,),
            ).fetchone()[0]
            conn.execute(
                "UPDATE transaction_rules SET action = 'contra_account', "
                "target = 'Liabilities:CreditCard', ledger = 'business' WHERE id = ?",
                (rule_id,),
            )
            conn.commit()
        rule = cs.get_transaction_rule(db_path, rule_id)
        assert rule["actions"] == [{
            "type": "book", "ledger": "business", "slot": "contra",
            "account": "Liabilities:CreditCard",
        }]
        assert rule["origin"] == "seed"
        assert MONARCH_CATEGORY_MAP[edited] not in [
            c["account"] for c in cs.list_categories(db_path)
        ]
        notes = json.loads(cs.get_meta(db_path, cs._RULES_V2_MIGRATION_NOTES))
        assert {"rule_id": rule_id, "reason": "seed-edited"} in notes

    def test_a_posting_rule_ordered_after_a_seed_is_reported(self, tmp_path):
        """In v1 the seed filled the slot first; in v2 a `book` beats a category."""
        category = next(iter(MONARCH_CATEGORY_MAP))
        db_path = tmp_path / "money.db"
        v1_rules_db(db_path, seed=True)
        with sqlite3.connect(db_path) as conn:
            seed_id = conn.execute(
                "SELECT id FROM transaction_rules WHERE match_value = ?", (category,),
            ).fetchone()[0]
        cs._INITIALISED.clear()
        with sqlite3.connect(db_path) as conn:
            _reset_v2(conn)
            for rid, kind, value, priority, field in (
                (1001, "iexact", category.upper(), 950, "category"),
                (1002, "contains", category[:3].lower(), 900, "category"),
                (1003, "iexact", category, 100, "category"),
                (1004, "iexact", "Not A Seed", 950, "category"),
                (1005, "contains", "Cafe", 950, "payee"),
            ):
                conn.execute(
                    "INSERT INTO transaction_rules(id, ledger, source, field, "
                    "match_kind, match_value, action, target, priority, enabled, "
                    "origin, note, created_at, updated_at) VALUES (?, '', 'monarch-api', ?, ?, "
                    "?, 'posting_account', 'Expenses:X', ?, 1, 'user', '', 't', 't')",
                    (rid, field, kind, value, priority),
                )
            conn.commit()
        notes = cs.get_transaction_rules_v2_migration_notes(db_path)
        shadows = {n["rule_id"]: n for n in notes}
        assert shadows[1001] == {
            "rule_id": 1001, "seed_rule_id": seed_id, "reason": "seed-shadow",
        }
        assert shadows[1002]["seed_rule_id"] == seed_id
        assert shadows[1005]["reason"] == "after-seed-tier"
        assert 1003 not in shadows and 1004 not in shadows

    def test_a_new_rule_never_reuses_a_v1_id(self, tmp_path):
        db_path = v1_rules_db(tmp_path / "money.db", [
            v1_rule_row(id=1),
            v1_rule_row(id=3, match_value="Consulting"),
        ], sequence=40)
        assert cs.delete_transaction_rule(db_path, 3) is True
        created = cs.create_transaction_rule(db_path, **{
            **V2_RULE, "conditions": [{"field": "payee", "op": "contains", "value": "New"}],
        })
        assert created["id"] > 40

    def test_init_db_three_times_leaves_the_counts_stable(self, tmp_path):
        db_path = v1_rules_db(tmp_path / "money.db", [v1_rule_row(id=200)], seed=True)

        def counts():
            with sqlite3.connect(db_path) as conn:
                return tuple(
                    conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("transaction_rules_v2", "money_categories", "money_tags")
                )

        cs.init_db(db_path)
        first = counts()
        for _ in range(2):
            cs._INITIALISED.clear()
            cs.init_db(db_path)
            assert counts() == first

    def test_a_failed_migration_keeps_the_v1_tables_and_refuses_rules(
        self, tmp_path, monkeypatch, caplog,
    ):
        """ISSUE-1280: with no v1 fallback left, a database whose v2 migration
        failed answers no rules at all rather than book without them, keeps
        the v1 table that holds them, and says so in the log."""
        from istota.money.core.transactions import load_import_rules

        db_path = tmp_path / "money.db"
        v1_rules_db(db_path, [v1_rule_row(id=4)])

        def boom(*args, **kwargs):
            raise RuntimeError("simulated failure")

        monkeypatch.setattr(cs, "_insert_rule_v2", boom)
        with caplog.at_level("WARNING", logger="istota.money.config_store"):
            cs.init_db(db_path)
        assert "v1 rule tables are kept" in caplog.text
        assert cs.get_meta(db_path, cs._RULES_V2_MIGRATION_SENTINEL) is None
        for read in (
            lambda: cs.load_rules_for_run(db_path, "monarch-api"),
            lambda: load_import_rules(db_path, "acme", "monarch-api"),
            lambda: cs.list_transaction_rules(db_path),
            lambda: cs.get_transaction_rule(db_path, 4),
            lambda: cs.create_transaction_rule(db_path, **V2_RULE),
            lambda: cs.update_transaction_rule(db_path, 4, **V2_RULE),
            lambda: cs.delete_transaction_rule(db_path, 4),
            lambda: cs.set_category_map_entry(db_path, None, "Rent", "Expenses:Rent"),
        ):
            with pytest.raises(cs.RulesNotMigratedError, match="not migrated yet"):
                read()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT id FROM transaction_rules").fetchall() == [(4,)]
            assert conn.execute(
                "SELECT COUNT(*) FROM transaction_rules_v2",
            ).fetchone()[0] == 0

        monkeypatch.undo()
        cs._INITIALISED.clear()
        assert 4 in [r.id for r in cs.load_rules_for_run(db_path, "monarch-api")]
        with cs._connect(db_path) as conn:
            assert not cs._has_table(conn, "transaction_rules")

    def test_a_database_whose_v1_migration_failed_waits_for_it(self, tmp_path):
        db_path = tmp_path / "money.db"
        v1_rules_db(db_path)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "DELETE FROM schema_meta WHERE key = ?", (cs._RULES_MIGRATION_SENTINEL,),
            )
            conn.commit()
        with cs._connect(db_path) as conn:
            cs._migrate_transaction_rules_v2(conn)
            assert not cs._rules_v2_migrated(conn)


class TestTransactionRuleMigration:
    def test_a_global_only_map_lands_at_the_wildcard_ledger(self, tmp_path):
        db_path = tmp_path / "money.db"
        legacy_db(
            db_path,
            accounts={"Chase": "Assets:Bank:Chase"},
            categories={"Software": "Expenses:Software"},
        )
        cs.init_db(db_path)
        # 200, not 100: a global rule is in scope for every run, so the global
        # map is the tier beneath every ledger's own.
        assert set(rule_tuples(db_path)) == {
            ("", "monarch-api", "account", "iexact", "Chase",
             "contra_account", "Assets:Bank:Chase", 200, "migrated"),
            ("", "monarch-api", "category", "iexact", "Software",
             "posting_account", "Expenses:Software", 200, "migrated"),
        }

    def test_a_profile_with_its_own_maps_lands_at_its_ledger(self, tmp_path):
        db_path = tmp_path / "money.db"
        legacy_db(
            db_path,
            categories={"Software": "Expenses:Global"},
            profiles=[{
                "name": "acme", "ledger": "acme",
                "categories": {"Software": "Expenses:Acme"},
            }],
        )
        cs.init_db(db_path)
        tuples = rule_tuples(db_path)
        assert ("acme", "monarch-api", "category", "iexact", "Software",
                "posting_account", "Expenses:Acme", 100, "migrated") in tuples
        assert ("", "monarch-api", "category", "iexact", "Software",
                "posting_account", "Expenses:Global", 200, "migrated") in tuples

    def test_a_profile_inheriting_global_gets_its_own_copy(self, tmp_path):
        """Old inheritance is replacement, not layering — a profile with one
        own rule ignored the whole global map — so the effective map is written
        out per profile rather than left to be layered."""
        db_path = tmp_path / "money.db"
        legacy_db(
            db_path,
            accounts={"Chase": "Assets:Bank:Chase"},
            categories={"Software": "Expenses:Software"},
            profiles=[{"name": "acme", "ledger": "acme"}],
        )
        cs.init_db(db_path)
        acme = rule_tuples(db_path, ledger="acme")
        assert ("acme", "monarch-api", "category", "iexact", "Software",
                "posting_account", "Expenses:Software", 100, "migrated") in acme
        assert ("acme", "monarch-api", "account", "iexact", "Chase",
                "contra_account", "Assets:Bank:Chase", 100, "migrated") in acme

    def test_exclude_tags_become_skip_rules_ahead_of_the_mapping_tier(self, tmp_path):
        db_path = tmp_path / "money.db"
        legacy_db(
            db_path,
            tags={"exclude": ["Hide"], "include": ["Biz"]},
            profiles=[{
                "name": "acme", "ledger": "acme",
                "tags": {"exclude": ["Personal"]},
            }],
        )
        cs.init_db(db_path)
        skips = rule_tuples(db_path, field="tag")
        assert ("", "", "tag", "iexact", "Hide", "skip", "", 50, "migrated") in skips
        assert ("acme", "", "tag", "iexact", "Personal", "skip", "", 50,
                "migrated") in skips
        assert all(r["priority"] < 100 for r in rule_rows(db_path, field="tag"))

    def test_include_tags_are_not_migrated(self, tmp_path):
        """An include list is a gate over the whole set, so a rule expressing it
        would mean something different depending on whether its siblings
        existed."""
        db_path = tmp_path / "money.db"
        legacy_db(db_path, tags={"include": ["Biz"], "exclude": ["Hide"]})
        cs.init_db(db_path)
        assert [r["match_value"] for r in rule_rows(db_path, field="tag")] == ["Hide"]
        assert cs.get_tag_filters(db_path, None) == {
            "include": ["Biz"], "exclude": ["Hide"],
        }
        with sqlite3.connect(db_path) as conn:
            rows = [
                tuple(r) for r in conn.execute(
                    "SELECT kind, tag FROM monarch_tag_filters"
                )
            ]
        assert ("include", "Biz") in rows

    def test_a_case_colliding_group_emits_an_exact_tier_and_one_representative(
        self, tmp_path,
    ):
        db_path = tmp_path / "money.db"
        legacy_db(db_path, categories={
            "Software": "Expenses:Upper",
            "software": "Expenses:Lower",
            "Rent": "Expenses:Rent",
        })
        cs.init_db(db_path)
        # The `exact` tier is derived from the `iexact` tier it belongs to, so a
        # global group sits at 190/200 rather than 90/100. Pinning it to one
        # constant would leave a global exact rule ahead of a profile's iexact
        # rule, which is the inversion the tiers exist to remove.
        assert {
            (r["match_kind"], r["match_value"], r["target"], r["priority"])
            for r in rule_rows(db_path, field="category")
        } == {
            ("exact", "Software", "Expenses:Upper", 190),
            ("exact", "software", "Expenses:Lower", 190),
            ("iexact", "Software", "Expenses:Upper", 200),
            ("iexact", "Rent", "Expenses:Rent", 200),
        }

    def test_the_representative_is_the_key_the_view_reads_first(self, tmp_path):
        """The representative has to be the key the *view* returns first.

        A migrated map cannot distinguish the two candidate rules, because
        `_legacy_category_map` reads `ORDER BY monarch_category` and hands the
        emitter a sorted dict either way. A caller-supplied dict can, so the
        property is pinned through the write path, where insertion order and
        the view's order genuinely disagree — `food` goes in first and `Food`
        comes back first.
        """
        db_path = tmp_path / "money.db"
        cs.replace_category_map(db_path, None, {
            "food": "Expenses:Lower", "Food": "Expenses:Upper",
        })
        representative = [
            r for r in rule_rows(db_path, field="category")
            if r["match_kind"] == "iexact"
        ]
        assert len(representative) == 1
        assert representative[0]["match_value"] == "Food"
        assert representative[0]["target"] == "Expenses:Upper"
        # And that is the account the dict view's own scan answers with, which
        # is the agreement the representative exists to keep.
        view = cs.get_category_map(db_path, None)
        assert next(iter(view)) == "Food"
        assert map_monarch_category_with_config(
            "FOOD", _config_with_categories(view),
        ) == "Expenses:Upper"

    def test_two_profiles_on_one_ledger_keep_the_first_and_record_the_clash(
        self, tmp_path,
    ):
        db_path = tmp_path / "money.db"
        legacy_db(db_path, profiles=[
            {"name": "alpha", "ledger": "shared",
             "categories": {"Software": "Expenses:Alpha"}},
            {"name": "beta", "ledger": "shared",
             "categories": {"Software": "Expenses:Beta"}},
        ])
        cs.init_db(db_path)
        rows = rule_rows(db_path, field="category")
        assert len(rows) == 1
        # Profiles are migrated in name order, so alpha's is the one written.
        assert rows[0]["target"] == "Expenses:Alpha"
        clash = [
            n for n in cs.get_transaction_rules_migration_notes(db_path)
            if n["reason"] == "duplicate"
        ]
        assert len(clash) == 1
        assert clash[0]["kept_rule_id"] == rows[0]["id"]
        assert clash[0]["kept_target"] == "Expenses:Alpha"
        assert clash[0]["dropped_target"] == "Expenses:Beta"

    def test_the_two_unrepresentable_map_keys_are_reported_not_dropped_silently(
        self, tmp_path,
    ):
        """Both are storable today, because `_check_map_account` validates the
        value and never the key. The empty-key case is a genuine behaviour
        change on a deployment that has one, which is why it is recorded."""
        db_path = tmp_path / "money.db"
        long_key = "L" * (rule_engine.MAX_SUBJECT_CHARS + 1)
        legacy_db(db_path, categories={
            "": "Expenses:Empty",
            long_key: "Expenses:Long",
            "Software": "Expenses:Software",
        })
        cs.init_db(db_path)
        assert [r["match_value"] for r in rule_rows(db_path)] == ["Software"]
        notes = cs.get_transaction_rules_migration_notes(db_path)
        assert {n["reason"] for n in notes} == {"empty-key", "over-long-key"}
        over_long = next(n for n in notes if n["reason"] == "over-long-key")
        assert over_long["key_length"] == len(long_key)
        assert over_long["limit"] == rule_engine.MAX_SUBJECT_CHARS

    def test_it_runs_once_and_a_re_init_changes_nothing(self, tmp_path):
        db_path = tmp_path / "money.db"
        legacy_db(
            db_path,
            categories={"Software": "Expenses:Software", "software": "Expenses:Lower"},
            tags={"exclude": ["Hide"]},
            profiles=[{"name": "acme", "ledger": "acme"}],
        )
        cs.init_db(db_path)
        first = cs.list_transaction_rules(db_path)
        for _ in range(2):
            cs.init_db(db_path)
        assert cs.list_transaction_rules(db_path) == first

    def test_a_failed_migration_leaves_nothing_behind_and_is_retried(
        self, tmp_path, monkeypatch,
    ):
        """The sentinel stays unwritten, the savepoint takes the partial write
        back, and the old tables keep the maps for the retry. Until then the
        views read nothing and a write is refused, since no rule table holds
        the map (ISSUE-1280)."""
        db_path = tmp_path / "money.db"
        legacy_db(db_path, categories={"Software": "Expenses:Software"})

        def boom(mapping, priority):
            raise RuntimeError("migration exploded")

        monkeypatch.setattr(cs, "_emit_map_entries", boom)
        cs.init_db(db_path)
        assert cs.get_meta(db_path, cs._RULES_MIGRATION_SENTINEL) is None
        assert cs.get_category_map(db_path, None) == {}
        with pytest.raises(cs.RulesNotMigratedError):
            cs.set_category_map_entry(db_path, None, "Rent", "Expenses:Rent")
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                "SELECT monarch_category FROM monarch_category_map",
            ).fetchall() == [("Software",)]
            assert conn.execute("SELECT COUNT(*) FROM transaction_rules").fetchone()[0] == 0

        monkeypatch.undo()
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        assert cs.get_category_map(db_path, None) == {"Software": "Expenses:Software"}
        with cs._connect(db_path) as conn:
            assert not cs._has_table(conn, "monarch_category_map")


def _tables(db_path):
    with sqlite3.connect(db_path) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _tag_filter_rows(db_path):
    with sqlite3.connect(db_path) as conn:
        return sorted(conn.execute(
            "SELECT profile_id, kind, tag FROM monarch_tag_filters",
        ).fetchall())


class TestTheV1RuleTablesAreDropped:
    """ISSUE-1280: once v2 is in force, the v1 table and the two map tables go,
    and the exclude rows with them; the include rows are the include tags'
    only home and stay."""

    LEGACY = ("transaction_rules", "monarch_account_map", "monarch_category_map")

    def test_before_v2_the_legacy_rows_still_count_as_stored_config(
        self, tmp_path, monkeypatch,
    ):
        """The legacy ACCOUNTING.md import asks this before overwriting the
        maps, and until v2 has run the old tables hold the only copy."""
        db_path = tmp_path / "money.db"
        legacy_db(db_path, categories={"Software": "Expenses:Software"})

        def boom(*args, **kwargs):
            raise RuntimeError("simulated failure")

        monkeypatch.setattr(cs, "_insert_rule_v2", boom)
        cs.init_db(db_path)
        assert not cs.rules_v2_migrated(db_path)
        assert cs.has_monarch_config_rows(db_path) is True

    def test_a_database_from_before_both_migrations_reaches_v2_and_drops(
        self, tmp_path,
    ):
        """The upgrade floor predates the v1 table, so the chain has to run
        from the maps alone: the table is created for the v1 migration."""
        db_path = tmp_path / "money.db"
        legacy_db(
            db_path,
            accounts={"Chase": "Assets:Bank:Chase"},
            categories={"Software": "Expenses:Software"},
            tags={"include": ["Biz"], "exclude": ["Hide"]},
            profiles=[{
                "name": "acme", "ledger": "acme",
                "categories": {"Travel": "Expenses:Travel"},
                "tags": {"include": ["Acme"]},
            }],
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute("DROP TABLE transaction_rules")
            conn.commit()
        cs.init_db(db_path)
        assert not set(self.LEGACY) & _tables(db_path)
        assert cs.get_category_map(db_path, None) == {"Software": "Expenses:Software"}
        assert cs.get_account_map(db_path, None) == {"Chase": "Assets:Bank:Chase"}
        assert cs.get_category_map(db_path, "acme") == {"Travel": "Expenses:Travel"}
        assert cs.get_tag_filters(db_path, None) == {"include": ["Biz"], "exclude": ["Hide"]}
        assert cs.get_tag_filters(db_path, "acme")["include"] == ["Acme"]
        assert [kind for _, kind, _ in _tag_filter_rows(db_path)] == ["include", "include"]

    def test_a_database_migrated_by_the_previous_release_drops_what_it_kept(
        self, tmp_path,
    ):
        db_path = tmp_path / "money.db"
        cs.save_monarch(db_path, MonarchConfig(
            credentials=MonarchCredentials(), sync=MonarchSyncSettings(),
            accounts={}, categories={"Software": "Expenses:Software"},
            tags=MonarchTagFilters(include=["Biz"], exclude=["Hide"]), profiles=[],
        ))
        ids = [r["id"] for r in cs.list_transaction_rules(db_path)]
        # What 0.57 left behind: the frozen tables and a stale exclude row.
        cs._INITIALISED.clear()
        with sqlite3.connect(db_path) as conn:
            cs._create_legacy_rule_tables(conn)
            conn.execute(
                "INSERT INTO monarch_category_map VALUES (0, 'Software', 'Expenses:Old')",
            )
            conn.execute("INSERT INTO monarch_tag_filters VALUES (0, 'exclude', 'Stale')")
            conn.commit()
        cs.init_db(db_path)
        assert not set(self.LEGACY) & _tables(db_path)
        assert _tag_filter_rows(db_path) == [(0, "include", "Biz")]
        assert [r["id"] for r in cs.list_transaction_rules(db_path)] == ids
        assert cs.get_category_map(db_path, None) == {"Software": "Expenses:Software"}
        assert cs.get_tag_filters(db_path, None) == {"include": ["Biz"], "exclude": ["Hide"]}

    def test_a_profile_with_no_ledger_keeps_its_rows_in_schema_meta(self, tmp_path, caplog):
        """No rule scope holds them, so before the drop the old tables were
        their only copy."""
        db_path = tmp_path / "money.db"
        legacy_db(db_path, profiles=[{
            "name": "loose", "ledger": "",
            "accounts": {"Amex": "Assets:Bank:Amex"},
            "tags": {"exclude": ["Hide"], "include": ["Biz"]},
        }])
        with caplog.at_level("WARNING", logger="istota.money.config_store"):
            cs.init_db(db_path)
        assert "1 monarch profile(s) with no ledger" in caplog.text
        assert json.loads(cs.get_meta(db_path, cs._RULES_V1_DROP_NOTES)) == [{
            "reason": "profile-without-ledger", "profile": "loose",
            "accounts": {"Amex": "Assets:Bank:Amex"}, "categories": {},
            "exclude": ["Hide"],
        }]
        assert not set(self.LEGACY) & _tables(db_path)
        assert cs.get_tag_filters(db_path, "loose") == {"include": ["Biz"], "exclude": []}


MIGRATION_SHAPES = {
    "empty": {},
    "global only": {
        "accounts": {"Chase": "Assets:Bank:Chase"},
        "categories": {"Software": "Expenses:Software"},
        "tags": {"include": ["Biz"], "exclude": ["Hide"]},
    },
    "profile with its own maps": {
        "categories": {"Software": "Expenses:Global"},
        "profiles": [{
            "name": "acme", "ledger": "acme",
            "accounts": {"Visa": "Liabilities:Visa"},
            "categories": {"Software": "Expenses:Acme"},
            "tags": {"exclude": ["Personal"]},
        }],
    },
    "profile inheriting global": {
        "accounts": {"Chase": "Assets:Bank:Chase"},
        "categories": {"Software": "Expenses:Software"},
        "profiles": [{"name": "acme", "ledger": "acme"}],
    },
    "case collisions": {
        "categories": {
            "Software": "Expenses:Upper",
            "software": "Expenses:Lower",
            "Rent": "Expenses:Rent",
        },
    },
    "two profiles, two ledgers": {
        "categories": {"Software": "Expenses:Global"},
        "profiles": [
            {"name": "acme", "ledger": "acme",
             "categories": {"Software": "Expenses:Acme"}},
            {"name": "personal", "ledger": "personal"},
        ],
    },
}


def v2_posting(db_path, ledger, category):
    """The posting account the v2 engine books for one category, or None.

    None when no rule decided it (no `book` and no category), which is where
    v1's `resolve` left the slot empty for the caller's fallback.
    """
    loaded = cs.load_rules_for_run(db_path, "monarch-api")
    compiled, dropped = rule_engine.compile_rules_v2_reporting(loaded)
    assert dropped == []
    txn = NormalizedTransaction(
        date=date(2026, 1, 1), payee="Acme", amount=Decimal("1"), category=category,
    )
    cls = rule_engine.classify(txn, rule_engine.rules_v2_in_scope(compiled, "monarch-api"))
    key = ledger.lower()
    if (
        (key, "posting") not in cls.book and ("", "posting") not in cls.book
        and cls.category_id is None
    ):
        return None
    return rule_engine.book_accounts(
        cls, txn, ledger=ledger, categories=cs.load_categories(db_path),
        fallback_contra="",
    )[0]


def _sorted_map(mapping):
    return dict(sorted((mapping or {}).items()))


def _legacy_tags(tags):
    tags = tags or {}
    return MonarchTagFilters(
        include=sorted(tags.get("include", [])), exclude=sorted(tags.get("exclude", [])),
    )


def load_monarch_shape(db_path, shape, *, migrate, monkeypatch):
    """`load_monarch` over one legacy shape, after the migration or as before it.

    The "before" reading is what the release before the rules read out of the
    old tables, which no code reads any more (ISSUE-1280): each map sorted by
    key, as `ORDER BY monarch_category` returned it, and a profile with no map
    of its own taking a copy of the global one. Everything else in the config
    is the migrated database's, since the maps are what the migration moved.
    """
    legacy_db(db_path, **shape)
    loaded = cs.load_monarch(db_path)
    if migrate:
        return loaded
    accounts = _sorted_map(shape.get("accounts"))
    categories = _sorted_map(shape.get("categories"))
    by_name = {p["name"]: p for p in shape.get("profiles", ())}
    profiles = [
        dataclasses.replace(
            profile,
            accounts=_sorted_map(by_name[profile.name].get("accounts")) or dict(accounts),
            categories=(
                _sorted_map(by_name[profile.name].get("categories")) or dict(categories)
            ),
            tags=_legacy_tags(by_name[profile.name].get("tags")),
        )
        for profile in loaded.profiles
    ]
    return dataclasses.replace(
        loaded, accounts=accounts, categories=categories,
        tags=_legacy_tags(shape.get("tags")), profiles=profiles,
    )


class TestTransactionRuleMigrationIsInert:
    """The stage's whole claim: `load_monarch` answers what it answered before.

    Each shape is built twice from identical legacy state — once with the
    migration suppressed, so the views read the old tables exactly as the
    previous release did, and once with it applied.
    """

    @pytest.mark.parametrize("name", sorted(MIGRATION_SHAPES))
    def test_load_monarch_is_unchanged(self, tmp_path, monkeypatch, name):
        shape = MIGRATION_SHAPES[name]
        before = load_monarch_shape(
            tmp_path / "before.db", shape, migrate=False, monkeypatch=monkeypatch,
        )
        after = load_monarch_shape(
            tmp_path / "after.db", shape, migrate=True, monkeypatch=monkeypatch,
        )
        assert after == before

    @pytest.mark.parametrize("name", sorted(MIGRATION_SHAPES))
    def test_map_iteration_order_is_unchanged(self, tmp_path, monkeypatch, name):
        """Dict equality ignores order, and order is part of the answer here:
        `map_monarch_category_with_config` scans the map in iteration order, so
        that is what a case-colliding group resolves through."""
        shape = MIGRATION_SHAPES[name]
        before = load_monarch_shape(
            tmp_path / "before.db", shape, migrate=False, monkeypatch=monkeypatch,
        )
        after = load_monarch_shape(
            tmp_path / "after.db", shape, migrate=True, monkeypatch=monkeypatch,
        )
        assert list(after.categories.items()) == list(before.categories.items())
        assert list(after.accounts.items()) == list(before.accounts.items())
        for old, new in zip(before.profiles, after.profiles):
            assert list(new.categories.items()) == list(old.categories.items())
            assert list(new.accounts.items()) == list(old.accounts.items())

    @pytest.mark.parametrize("name", sorted(MIGRATION_SHAPES))
    @pytest.mark.parametrize("category", [
        "Software", "software", "SOFTWARE", "SoFtWaRe", "Rent", "rent",
        "Not In Any Map", "",
    ])
    def test_the_resolved_account_is_unchanged(
        self, tmp_path, monkeypatch, name, category,
    ):
        """The property the migration exists to preserve, asserted through the
        lookup itself rather than through the dict it reads."""
        shape = MIGRATION_SHAPES[name]
        before = load_monarch_shape(
            tmp_path / "before.db", shape, migrate=False, monkeypatch=monkeypatch,
        )
        after = load_monarch_shape(
            tmp_path / "after.db", shape, migrate=True, monkeypatch=monkeypatch,
        )
        pairs = [(before, after)] + [
            (as_profile_config(before, old), as_profile_config(after, new))
            for old, new in zip(before.profiles, after.profiles)
        ]
        for old_cfg, new_cfg in pairs:
            assert (
                map_monarch_category_with_config(category, new_cfg)
                == map_monarch_category_with_config(category, old_cfg)
            )


class TestTheMigratedRulesResolveAsTheOldLookupDid:
    """The migration's real claim, asserted through the engine rather than the
    dict view.

    The dict views cannot see this. A colliding group emits an `exact` rule for
    every member *and* one `iexact` rule for the representative, and flattening
    to `{match_value: target}` makes the representative redundant — so the views
    answer identically whichever member is chosen, while the engine answers
    differently for a casing no member spells. Only a real `resolve` pass over
    the rules the migration actually wrote can tell them apart.

    Scoped to the global rule set on purpose. A profile ledger also pulls in
    every `ledger=''` rule, which is a precedence question `load_rules_for_run`
    raises and nothing answers until Stage 3 puts the engine on the import path.
    """

    CASES = [
        "Software", "software", "SOFTWARE", "SoFtWaRe",
        "Rent", "rent", "RENT",
        "Groceries", "groceries", "Not In Any Map", "", "  ",
    ]

    @staticmethod
    def _engine_account(db_path, category):
        posting = v2_posting(db_path, "", category)
        if posting is not None:
            return posting
        return f"Expenses:Uncategorized:{account_component(category)}"

    @pytest.mark.parametrize("name", sorted(MIGRATION_SHAPES))
    @pytest.mark.parametrize("category", CASES)
    def test_the_engine_answers_what_the_old_lookup_answered(
        self, tmp_path, monkeypatch, name, category,
    ):
        shape = MIGRATION_SHAPES[name]
        legacy = load_monarch_shape(
            tmp_path / "legacy.db", shape, migrate=False, monkeypatch=monkeypatch,
        )
        db_path = legacy_db(tmp_path / "migrated.db", keep_seed=True, **shape)
        cs.init_db(db_path)
        assert self._engine_account(db_path, category) == (
            map_monarch_category_with_config(category, legacy)
        )

    def test_an_unseen_casing_resolves_through_the_groups_representative(
        self, tmp_path, monkeypatch,
    ):
        """The case the whole `exact` tier exists for, spelled out.

        `SOFTWARE` matches neither stored key exactly, so the old scan falls to
        the first case-insensitive match in map order — and the migration has to
        emit that key as the group's `iexact` rule or the engine answers with
        the other account.
        """
        shape = {"categories": {
            "Software": "Expenses:Upper", "software": "Expenses:Lower",
        }}
        legacy = load_monarch_shape(
            tmp_path / "legacy.db", shape, migrate=False, monkeypatch=monkeypatch,
        )
        assert map_monarch_category_with_config("SOFTWARE", legacy) == "Expenses:Upper"
        db_path = legacy_db(tmp_path / "migrated.db", keep_seed=True, **shape)
        cs.init_db(db_path)
        assert self._engine_account(db_path, "SOFTWARE") == "Expenses:Upper"
        assert self._engine_account(db_path, "software") == "Expenses:Lower"


class TestTheGlobalTierLayersBeneathAProfilesOwn:
    """A `ledger=''` rule is in scope for every run, so the global map is
    layered under a profile's whether or not anybody chose it. What the tier
    priorities decide is the order — and at one shared priority the order fell
    to the ids, which the migration assigns global-scope-first, so a profile's
    own rule lost to the global rule for a key it explicitly overrode.

    Both halves are asserted, because the second is a deliberate behaviour
    change rather than a side effect: old replacement semantics dropped a key
    the profile's map did not carry through to the seed tier.
    """

    SHAPE = {
        "categories": {
            "Software": "Expenses:Global:Software",
            "Groceries": "Expenses:Global:Groceries",
        },
        "profiles": [{
            "name": "biz", "ledger": "personal",
            "categories": {"Software": "Expenses:Biz:Software"},
        }],
    }

    @staticmethod
    def _resolved(db_path, ledger, category):
        return v2_posting(db_path, ledger, category)

    def test_the_profiles_own_rule_wins_for_a_key_it_carries(self, tmp_path):
        db_path = legacy_db(tmp_path / "money.db", **self.SHAPE)
        cs.init_db(db_path)
        assert self._resolved(db_path, "personal", "Software") == (
            "Expenses:Biz:Software"
        )

    def test_the_global_rule_applies_for_a_key_the_profile_does_not_carry(
        self, tmp_path,
    ):
        """The accepted behaviour change. Old replacement semantics dropped
        this through to the seed tier; it now resolves from the global rule."""
        db_path = legacy_db(tmp_path / "money.db", **self.SHAPE)
        cs.init_db(db_path)
        assert self._resolved(db_path, "personal", "Groceries") == (
            "Expenses:Global:Groceries"
        )

    def test_the_tiers_are_visible_on_the_rows(self, tmp_path):
        db_path = legacy_db(tmp_path / "money.db", **self.SHAPE)
        cs.init_db(db_path)
        by_scope = {
            (r["ledger"], r["match_value"]): r["priority"]
            for r in rule_rows(db_path, field="category")
        }
        assert by_scope[("personal", "Software")] == 100
        assert by_scope[("", "Software")] == 200
        assert by_scope[("", "Groceries")] == 200

    def test_a_global_collision_group_does_not_outrank_a_profiles_own_rule(
        self, tmp_path,
    ):
        """Why the `exact` tier is derived rather than named.

        A global map with a case collision emits `exact` rules, and pinning
        those to one constant put them at 90 — ahead of a profile's `iexact`
        rule at 100. That is the same inversion as the flat-tier case,
        restricted to case-colliding keys, where it is that much harder to see.
        """
        db_path = legacy_db(tmp_path / "money.db", categories={
            "Software": "Expenses:Global:Upper",
            "software": "Expenses:Global:Lower",
        }, profiles=[{
            "name": "biz", "ledger": "personal",
            "categories": {"Software": "Expenses:Biz:Software"},
        }])
        cs.init_db(db_path)
        assert self._resolved(db_path, "personal", "Software") == (
            "Expenses:Biz:Software"
        )
        # And the global group still resolves for a ledger of its own.
        assert self._resolved(db_path, "other", "software") == (
            "Expenses:Global:Lower"
        )

    def test_a_write_through_the_old_endpoints_keeps_the_global_tier(
        self, tmp_path,
    ):
        """The compatibility writers take the tier from the same place the
        migration does, or a `PUT` of the global category map after the
        migration would land at the profile tier and put the inversion back."""
        db_path = legacy_db(tmp_path / "money.db", **self.SHAPE)
        cs.init_db(db_path)
        cs.replace_category_map(db_path, None, {
            "Software": "Expenses:Global:Rewritten",
            "Groceries": "Expenses:Global:Groceries",
        })
        assert self._resolved(db_path, "personal", "Software") == (
            "Expenses:Biz:Software"
        )
        assert cs.set_category_map_entry(
            db_path, None, "Meals", "Expenses:Global:Meals",
        ) == "created"
        assert [
            r["priority"] for r in rule_rows(db_path, ledger="", field="category")
        ] == [200, 200, 200]


V1_RULE = {
    "ledger": "acme",
    "source": "monarch-api",
    "field": "category",
    "match_kind": "iexact",
    "match_value": "Software",
    "action": "posting_account",
    "target": "Expenses:Business:Software",
    "priority": 100,
    "enabled": True,
    "origin": "user",
    "note": "",
}


def v1_row(db_path, rule_id):
    return rule_engine.rule_v2_as_v1_dict(cs.get_transaction_rule(db_path, rule_id))


def create_v1(db_path, **fields):
    """Store a rule written in v1's shape, as the migration would, and read
    back its v1 row: what the dict views see of it."""
    clean = {
        "ledger": "", "source": "", "match_kind": "iexact", "target": "",
        "priority": rule_engine.DEFAULT_PRIORITY, "enabled": True, "origin": "",
        "note": "", **fields,
    }
    converted = rule_engine.v1_to_v2(rule_engine.Rule(id=0, **clean))
    del converted["id"]
    return rule_engine.rule_v2_as_v1_dict(cs.create_transaction_rule(db_path, **converted))


class TestCompatibilityViews:
    def test_the_category_map_round_trips_through_the_rules(self, tmp_path):
        db_path = tmp_path / "money.db"
        mapping = {"Software": "Expenses:Software", "Rent": "Expenses:Rent"}
        cs.replace_category_map(db_path, None, mapping)
        assert cs.get_category_map(db_path, None) == mapping
        assert {r["match_value"] for r in rule_rows(db_path, field="category")} == {
            "Software", "Rent",
        }
        cs.replace_category_map(db_path, None, {"Rent": "Expenses:Rent"})
        assert cs.get_category_map(db_path, None) == {"Rent": "Expenses:Rent"}

    def test_the_account_map_round_trips_through_the_rules(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_monarch_profile(db_path, "acme", ledger="acme")
        cs.replace_account_map(db_path, "acme", {"Visa": "Liabilities:Visa"})
        assert cs.get_account_map(db_path, "acme") == {"Visa": "Liabilities:Visa"}
        assert rule_tuples(db_path, field="account") == [
            ("acme", "monarch-api", "account", "iexact", "Visa",
             "contra_account", "Liabilities:Visa", 100, "user"),
        ]

    def test_a_contains_rule_survives_a_full_dict_put(self, tmp_path):
        """The precise contract: a rule the dict view cannot represent is
        omitted from GET and preserved by PUT."""
        db_path = tmp_path / "money.db"
        cs.set_category_map_entry(db_path, None, "Software", "Expenses:Software")
        survivor = create_v1(
            db_path,
            **{**V1_RULE, "ledger": "", "match_kind": "contains",
               "match_value": "coffee", "target": "Expenses:Coffee"},
        )
        assert cs.get_category_map(db_path, None) == {"Software": "Expenses:Software"}
        cs.replace_category_map(db_path, None, {"Rent": "Expenses:Rent"})
        assert cs.get_category_map(db_path, None) == {"Rent": "Expenses:Rent"}
        assert cs.get_transaction_rule(db_path, survivor["id"]) is not None

    def test_a_multi_condition_rule_survives_a_full_dict_put(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.set_category_map_entry(db_path, None, "Software", "Expenses:Software")
        survivor = cs.create_transaction_rule(db_path, source="monarch-api", conditions=[
            {"field": "category", "op": "iexact", "value": "Software"},
            {"field": "amount", "op": "gt", "value": "100"},
        ], actions=[{"type": "book", "ledger": "", "slot": "posting",
                     "account": "Expenses:Big-Software"}])
        assert cs.get_category_map(db_path, None) == {"Software": "Expenses:Software"}
        cs.replace_category_map(db_path, None, {})
        assert cs.get_category_map(db_path, None) == {}
        assert cs.get_transaction_rule(db_path, survivor["id"]) == survivor

    def test_a_disabled_rule_is_omitted_and_preserved_the_same_way(self, tmp_path):
        db_path = tmp_path / "money.db"
        off = create_v1(
            db_path,
            **{**V1_RULE, "ledger": "", "match_value": "Dormant",
               "enabled": False},
        )
        assert cs.get_category_map(db_path, None) == {}
        cs.replace_category_map(db_path, None, {"Rent": "Expenses:Rent"})
        assert v1_row(db_path, off["id"])["enabled"] is False

    def test_writing_a_key_a_disabled_rule_holds_switches_it_back_on(self, tmp_path):
        """The unique index covers a disabled row too, so the alternative is a
        second row it would refuse."""
        db_path = tmp_path / "money.db"
        off = create_v1(
            db_path,
            **{**V1_RULE, "ledger": "", "match_value": "Dormant",
               "enabled": False},
        )
        assert cs.set_category_map_entry(
            db_path, None, "Dormant", "Expenses:Awake",
        ) == "created"
        again = v1_row(db_path, off["id"])
        assert again["enabled"] is True
        assert again["target"] == "Expenses:Awake"

    def test_setting_a_key_that_collides_grows_the_exact_tier(self, tmp_path):
        """The collision encoding is a property of the map, not of a key, so a
        per-key write has to re-derive the scope's whole emission."""
        db_path = tmp_path / "money.db"
        cs.set_category_map_entry(db_path, None, "Software", "Expenses:Upper")
        assert cs.set_category_map_entry(
            db_path, None, "software", "Expenses:Lower",
        ) == "created"
        assert {
            (r["match_kind"], r["match_value"], r["target"])
            for r in rule_rows(db_path, field="category")
        } == {
            ("exact", "Software", "Expenses:Upper"),
            ("exact", "software", "Expenses:Lower"),
            ("iexact", "Software", "Expenses:Upper"),
        }
        assert cs.get_category_map(db_path, None) == {
            "Software": "Expenses:Upper", "software": "Expenses:Lower",
        }

    def test_unsetting_a_groups_representative_promotes_the_next_member(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.replace_category_map(db_path, None, {
            "Software": "Expenses:Upper", "software": "Expenses:Lower",
        })
        assert cs.unset_category_map_entry(db_path, None, "Software") is True
        assert rule_tuples(db_path, field="category") == [
            ("", "monarch-api", "category", "iexact", "software",
             "posting_account", "Expenses:Lower", 200, "user"),
        ]
        assert cs.get_category_map(db_path, None) == {"software": "Expenses:Lower"}

    def test_an_untouched_rule_keeps_its_id_priority_and_note(self, tmp_path):
        db_path = tmp_path / "money.db"
        kept = create_v1(
            db_path,
            **{**V1_RULE, "ledger": "", "match_value": "Rent",
               "target": "Expenses:Rent", "priority": 7, "note": "hand-tuned"},
        )
        cs.set_category_map_entry(db_path, None, "Software", "Expenses:Software")
        assert v1_row(db_path, kept["id"]) == kept

    def test_the_set_entry_states_are_unchanged(self, tmp_path):
        db_path = tmp_path / "money.db"
        assert cs.set_category_map_entry(
            db_path, None, "Software", "Expenses:A",
        ) == "created"
        assert cs.set_category_map_entry(
            db_path, None, "Software", "Expenses:A",
        ) == "noop"
        assert cs.set_category_map_entry(
            db_path, None, "Software", "Expenses:B",
        ) == "updated"
        assert cs.unset_category_map_entry(db_path, None, "Software") is True
        assert cs.unset_category_map_entry(db_path, None, "Software") is False

    def test_tag_filters_read_include_from_the_old_table_and_exclude_from_rules(
        self, tmp_path,
    ):
        db_path = tmp_path / "money.db"
        cs.upsert_monarch_profile(db_path, "acme", ledger="acme")
        assert cs.add_tag_filter(db_path, "acme", "include", "Biz") == "created"
        assert cs.add_tag_filter(db_path, "acme", "exclude", "Hide") == "created"
        assert cs.add_tag_filter(db_path, "acme", "exclude", "Hide") == "noop"
        assert cs.get_tag_filters(db_path, "acme") == {
            "include": ["Biz"], "exclude": ["Hide"],
        }
        assert rule_tuples(db_path, field="tag") == [
            ("acme", "", "tag", "iexact", "Hide", "skip", "", 50, "user"),
        ]
        with sqlite3.connect(db_path) as conn:
            kinds = {
                r[0] for r in conn.execute("SELECT kind FROM monarch_tag_filters")
            }
        assert kinds == {"include"}
        assert cs.remove_tag_filter(db_path, "acme", "exclude", "Hide") is True
        assert cs.remove_tag_filter(db_path, "acme", "exclude", "Hide") is False
        assert cs.get_tag_filters(db_path, "acme") == {"include": ["Biz"], "exclude": []}

    def test_replace_tag_filters_rewrites_both_halves(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.replace_tag_filters(db_path, None, ["Biz"], ["Hide"])
        assert cs.get_tag_filters(db_path, None) == {
            "include": ["Biz"], "exclude": ["Hide"],
        }
        cs.replace_tag_filters(db_path, None, [], ["Personal"])
        assert cs.get_tag_filters(db_path, None) == {
            "include": [], "exclude": ["Personal"],
        }

    def test_a_wholesale_save_clears_a_dropped_profiles_scope(self, tmp_path):
        """Rules carry a ledger, not a profile id, so the FK cascade that used
        to take a dropped profile's maps cannot reach them."""
        db_path = tmp_path / "money.db"
        cfg = cs.monarch_config_from_toml_dict(tomli.loads(MONARCH_TOML))
        cs.save_monarch(db_path, cfg)
        assert rule_rows(db_path, ledger="acme")
        cs.save_monarch(db_path, MonarchConfig(
            credentials=MonarchCredentials(),
            sync=MonarchSyncSettings(),
            accounts={}, categories={}, tags=MonarchTagFilters(), profiles=[],
        ), replace_collections=True)
        assert rule_rows(db_path) == []
        assert cs.load_monarch(db_path).profiles == []

    def test_deleting_a_profile_clears_the_maps_only_it_expressed(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_monarch_profile(db_path, "acme", ledger="acme")
        cs.set_category_map_entry(db_path, "acme", "Software", "Expenses:Acme")
        assert cs.delete_monarch_profile(db_path, "acme") is True
        assert rule_rows(db_path, ledger="acme") == []

    def test_deleting_one_of_two_profiles_on_a_ledger_keeps_the_shared_scope(
        self, tmp_path,
    ):
        db_path = tmp_path / "money.db"
        cs.upsert_monarch_profile(db_path, "alpha", ledger="shared")
        cs.upsert_monarch_profile(db_path, "beta", ledger="shared")
        cs.set_category_map_entry(db_path, "alpha", "Software", "Expenses:Shared")
        assert cs.delete_monarch_profile(db_path, "alpha") is True
        assert cs.get_category_map(db_path, "beta") == {"Software": "Expenses:Shared"}


class TestDeletingAProfileAfterTheSwitch:
    """Once Monarch feeds the store, a profile's ledger-scoped rules are the
    store's (contras, the re-scoped exclude-tag skips): deleting the profile
    leaves them."""

    def test_the_rules_stay(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_monarch_profile(db_path, "acme", ledger="acme")
        cs.set_account_map_entry(db_path, "acme", "Acme Card", "Liabilities:Acme:Card")
        cs.set_category_map_entry(db_path, "acme", "Software", "Expenses:Acme")
        cs.add_tag_filter(db_path, "acme", "exclude", "Personal")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO monarch_settings(key, value) VALUES ('intake_mode', '\"store\"')"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
        before = rule_rows(db_path, ledger="acme")
        assert len(before) == 3
        assert cs.delete_monarch_profile(db_path, "acme") is True
        assert rule_rows(db_path, ledger="acme") == before
        assert [p.name for p in cs.load_monarch(db_path).profiles] == []


class TestAProfileWithNoLedgerHasNoRuleScope:
    """A ledger-scoped store cannot hold a map for a profile with no ledger.

    `''` is the *global* scope, so resolving an empty ledger to it puts the
    profile's map where the global map lives — and a write there clears and
    rewrites the global map rather than merging with it. With the old
    `profile_id`-keyed tables gone (ISSUE-1280) such a profile has no maps: a
    write that would give it one is refused, and nothing else is touched.
    """

    @staticmethod
    def _cfg(profile_ledger, **profile_maps):
        return MonarchConfig(
            credentials=MonarchCredentials(),
            sync=MonarchSyncSettings(),
            accounts={"Chase": "Assets:Bank:Chase"},
            categories={"Software": "Expenses:Software"},
            tags=MonarchTagFilters(),
            profiles=[MonarchProfile(
                name="p", ledger=profile_ledger, sync=MonarchSyncSettings(),
                accounts=profile_maps.get("accounts", {}),
                categories=profile_maps.get("categories", {}),
                tags=profile_maps.get("tags", MonarchTagFilters()),
            )],
        )

    def test_it_does_not_overwrite_the_global_map(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.save_monarch(db_path, self._cfg("acme"))
        refused = self._cfg(
            "", accounts={"Amex": "Assets:Bank:Amex"},
            categories={"Travel": "Expenses:Travel"},
        )
        with pytest.raises(ValueError, match="monarch profile p has no ledger"):
            cs.save_monarch(db_path, refused)
        loaded = cs.load_monarch(db_path)
        assert loaded.accounts == {"Chase": "Assets:Bank:Chase"}
        assert loaded.categories == {"Software": "Expenses:Software"}
        assert loaded.profiles[0].ledger == "acme"

    def test_it_holds_include_tags_and_no_maps(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.save_monarch(db_path, self._cfg("", tags=MonarchTagFilters(include=["Biz"])))
        assert [r["match_value"] for r in rule_rows(db_path)] == ["Chase", "Software"]
        assert cs.get_category_map(db_path, "p") == {}
        assert cs.get_tag_filters(db_path, "p") == {"include": ["Biz"], "exclude": []}
        for write in (
            lambda: cs.set_category_map_entry(db_path, "p", "Meals", "Expenses:Meals"),
            lambda: cs.add_tag_filter(db_path, "p", "exclude", "Hide"),
            lambda: cs.replace_tag_filters(db_path, "p", ["Biz"], ["Hide"]),
        ):
            with pytest.raises(ValueError, match="has no ledger"):
                write()
        assert cs.add_tag_filter(db_path, "p", "include", "Ops") == "created"
        assert cs.get_category_map(db_path, None) == {"Software": "Expenses:Software"}

    def test_a_ledger_cannot_be_blanked_on_update(self, tmp_path):
        """`ledger` is required on create and was blankable on update — a plain
        gap in a NOT NULL column that became load-bearing when the maps moved
        into a ledger-scoped table."""
        db_path = tmp_path / "money.db"
        cs.upsert_monarch_profile(db_path, "acme", ledger="acme")
        with pytest.raises(ValueError, match="non-empty ledger"):
            cs.upsert_monarch_profile(db_path, "acme", ledger="")
        assert cs.list_monarch_profiles(db_path)[0]["ledger"] == "acme"


class TestTwoProfilesOnOneLedgerShareOneScope:
    """The one shape a ledger-scoped store cannot round-trip.

    Writing the profiles in turn is worse than lossy: each `clear=True` pass
    deletes what the previous profile wrote, so the whole of the first
    profile's map disappears rather than losing only the contested keys. They
    are merged instead, first profile winning a contested key — the rule the
    migration already applies to the same contradiction.
    """

    @staticmethod
    def _cfg():
        def profile(name, categories):
            return MonarchProfile(
                name=name, ledger="shared", sync=MonarchSyncSettings(),
                accounts={}, categories=categories, tags=MonarchTagFilters(),
            )
        return MonarchConfig(
            credentials=MonarchCredentials(), sync=MonarchSyncSettings(),
            accounts={}, categories={"Gg": "Expenses:G"},
            tags=MonarchTagFilters(),
            profiles=[
                profile("alpha", {"Aa": "Expenses:A", "Cc": "Expenses:FromAlpha"}),
                profile("beta", {"Bb": "Expenses:B", "Cc": "Expenses:FromBeta"}),
            ],
        )

    def test_neither_profiles_map_is_lost(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.save_monarch(db_path, self._cfg())
        for profile in cs.load_monarch(db_path).profiles:
            assert "Aa" in profile.categories
            assert "Bb" in profile.categories

    def test_the_earlier_profile_wins_a_contested_key(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.save_monarch(db_path, self._cfg())
        assert cs.get_category_map(db_path, "alpha")["Cc"] == "Expenses:FromAlpha"


class TestARuleTheViewCannotSeeDoesNotWedgeTheMapWriters:
    def test_a_shadowing_rule_on_another_source_is_not_mistaken_for_the_maps(
        self, tmp_path,
    ):
        """`_view_rows` spans two sources, so keying the sync on
        `(match_kind, match_value)` alone collapsed two distinct rows onto one
        key and updated or deleted the wrong one."""
        db_path = tmp_path / "money.db"
        cs.set_category_map_entry(db_path, None, "Zzz", "Expenses:B")
        create_v1(
            db_path, ledger="", source="", field="category", match_kind="iexact",
            match_value="Zzz", action="posting_account", target="Expenses:A",
            priority=10, origin="user",
        )
        assert cs.get_category_map(db_path, None) == {"Zzz": "Expenses:A"}
        assert cs.set_category_map_entry(
            db_path, None, "Zzz", "Expenses:C",
        ) == "updated"
        assert cs.get_category_map(db_path, None) == {"Zzz": "Expenses:C"}
        assert cs.unset_category_map_entry(db_path, None, "Zzz") is True
        assert cs.get_category_map(db_path, None) == {}

    def test_the_seed_origin_is_reserved_for_the_store(self, tmp_path):
        """A caller-set `origin='seed'` inside a map's scope is a wedge, not a
        mislabel: every view excludes it while the unique index does not, so
        the sync would take the insert branch and raise for that key for good.
        """
        db_path = tmp_path / "money.db"
        fields = {
            "source": "monarch-api",
            "conditions": [{"field": "category", "op": "iexact", "value": "Zzz"}],
            "actions": [{"type": "book", "ledger": "", "slot": "posting",
                         "account": "Expenses:A"}],
        }
        with pytest.raises(ValueError, match="reserved"):
            cs.create_transaction_rule(db_path, **fields, origin="seed")
        rule = cs.create_transaction_rule(db_path, **fields)
        with pytest.raises(ValueError, match="reserved"):
            cs.update_transaction_rule(db_path, rule["id"], **fields, origin="seed")

    def test_a_map_write_beside_a_row_the_view_cannot_see(self, tmp_path):
        """However a seed-labelled rule with a map's conditions got there, the
        view leaves it out and a map write adds its own rule beside it rather
        than raising: the v2 key index is not unique."""
        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        with cs._connect(db_path) as conn:
            cs._insert_rule_v2(conn, {
                "name": "", "source": "monarch-api", "priority": 100,
                "enabled": True, "origin": "seed", "note": "",
                "conditions": [{"field": "category", "op": "iexact", "value": "Zzz"}],
                "actions": [{"type": "book", "ledger": "", "slot": "posting",
                             "account": "Expenses:A"}],
            })
        assert cs.get_category_map(db_path, None) == {}
        assert cs.set_category_map_entry(
            db_path, None, "Zzz", "Expenses:B",
        ) == "created"
        assert cs.get_category_map(db_path, None) == {"Zzz": "Expenses:B"}


class TestMapKeysAreCheckedOnWrite:
    """Both shapes are storable in the old tables today, because
    `_check_map_account` validates the value and never the key. A rule cannot
    carry either, so a write is refused rather than silently dropped."""

    @pytest.mark.parametrize("key", ["", "   "])
    def test_an_empty_key_is_refused(self, tmp_path, key):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="non-empty"):
            cs.set_category_map_entry(db_path, None, key, "Expenses:X")
        with pytest.raises(ValueError, match="non-empty"):
            cs.replace_account_map(db_path, None, {key: "Assets:Bank"})
        assert rule_rows(db_path) == []

    @pytest.mark.parametrize("length", [
        rule_engine.MAX_MATCH_VALUE_CHARS + 1,
        rule_engine.MAX_SUBJECT_CHARS + 1,
    ])
    def test_an_over_long_key_is_refused(self, tmp_path, length):
        """The bound is `MAX_MATCH_VALUE_CHARS`, not the wider subject cap.

        A key between the two stores a rule that fires and that
        `update_transaction_rule` then refuses every edit to, since it
        revalidates the whole record — including switching the rule off.
        """
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="longer than"):
            cs.set_category_map_entry(db_path, None, "L" * length, "Expenses:X")
        assert rule_rows(db_path) == []

    def test_an_over_long_tag_is_refused_on_the_replace_path_too(self, tmp_path):
        db_path = tmp_path / "money.db"
        with pytest.raises(ValueError, match="longer than"):
            cs.replace_tag_filters(
                db_path, None, [], ["T" * (rule_engine.MAX_MATCH_VALUE_CHARS + 1)],
            )
        with pytest.raises(ValueError, match="non-empty"):
            cs.replace_tag_filters(db_path, None, [], ["  "])
        assert rule_rows(db_path) == []

    def test_a_carried_but_uneditable_key_is_reported_by_the_migration(
        self, tmp_path,
    ):
        """Between the two caps the rule works, so dropping it would change what
        the deployment posts to fix an editing problem. It is carried and
        named instead."""
        db_path = tmp_path / "money.db"
        key = "L" * (rule_engine.MAX_MATCH_VALUE_CHARS + 1)
        legacy_db(db_path, categories={key: "Expenses:Long"})
        cs.init_db(db_path)
        assert cs.get_category_map(db_path, None) == {key: "Expenses:Long"}
        notes = cs.get_transaction_rules_migration_notes(db_path)
        assert [n["reason"] for n in notes] == ["uneditable-key"]
        assert notes[0]["limit"] == rule_engine.MAX_MATCH_VALUE_CHARS


class TestPaymentDetectionStorage:
    def test_upgrade_defaults_and_round_trip(self, tmp_path):
        import sqlite3

        db_path = tmp_path / "money.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute("""CREATE TABLE invoicing_companies (
                key TEXT PRIMARY KEY, name TEXT NOT NULL, address TEXT,
                email TEXT, payment_instructions TEXT, logo TEXT,
                ar_account TEXT, bank_account TEXT, currency TEXT
            )""")
            conn.execute("INSERT INTO invoicing_companies(key, name) VALUES ('acme', 'Acme')")
        company = cs.load_invoicing(db_path).companies["acme"]
        assert company.payment_detection_enabled is False
        assert company.payment_detection_ledger == ""
        assert company.payment_detection_income_account == ""
        company, state = cs.upsert_company(
            db_path, "acme", payment_detection_enabled=True,
            payment_detection_ledger="Business",
            payment_detection_income_account="Income:Consulting",
        )
        assert state == "updated"
        cs._INITIALISED.pop(str(db_path))
        cs.init_db(db_path)
        cfg = cs.load_invoicing(db_path)
        assert cfg.companies["acme"] == company
        exported = cs.invoicing_to_toml_dict(cfg)
        assert cs.invoicing_config_from_toml_dict(exported).companies["acme"] == company
        cs.save_invoicing(db_path, cs.invoicing_config_from_toml_dict(exported))
        assert cs.load_invoicing(db_path).companies["acme"] == company
        disabled, _ = cs.upsert_company(db_path, "acme", payment_detection_enabled=False)
        assert disabled.payment_detection_enabled is False
        assert disabled.payment_detection_ledger == "Business"
        assert disabled.payment_detection_income_account == "Income:Consulting"
        assert cs.upsert_company(db_path, "acme", payment_detection_enabled=False)[1] == "noop"

    def test_legacy_toml_parser_keeps_detection_settings(self, tmp_path):
        from istota.money.core.invoicing import parse_invoicing_config

        path = tmp_path / "invoicing.toml"
        path.write_text(
            '[companies.acme]\nname = "Acme"\n'
            'payment_detection_enabled = true\n'
            'payment_detection_ledger = "Business"\n'
            'payment_detection_income_account = "Income:Consulting"\n'
        )
        company = parse_invoicing_config(path).companies["acme"]
        assert company.payment_detection_enabled is True
        assert company.payment_detection_ledger == "Business"
        assert company.payment_detection_income_account == "Income:Consulting"

    @pytest.mark.parametrize("enabled", [1, 0, "true", "false", None])
    def test_store_requires_strict_boolean(self, tmp_path, enabled):
        db_path = tmp_path / "money.db"
        cs.upsert_company(db_path, "acme")
        with pytest.raises(ValueError, match="payment_detection_enabled"):
            cs.upsert_company(db_path, "acme", payment_detection_enabled=enabled)


# =============================================================================
# Categories and tags
# =============================================================================


SOFTWARE = {
    "name": "Software", "group_name": "Business", "kind": "expense",
    "account": "Expenses:Business:Software",
}


def make_rules_v2_table(db_path) -> None:
    """The v2 rules table as the spec gives it, ahead of the stage that owns it.

    `IF NOT EXISTS`, so this keeps working once `SCHEMA` creates the table.
    """
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS transaction_rules_v2 ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL DEFAULT '', "
            "source TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 100, "
            "enabled INTEGER NOT NULL DEFAULT 1, origin TEXT NOT NULL DEFAULT 'user', "
            "note TEXT NOT NULL DEFAULT '', conditions_json TEXT NOT NULL, "
            "conditions_key TEXT NOT NULL, actions_json TEXT NOT NULL, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
        )


def insert_rule_v2(db_path, actions: list[dict], *, key: str) -> int:
    import json

    with sqlite3.connect(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO transaction_rules_v2(conditions_json, conditions_key, "
            "actions_json, created_at, updated_at) VALUES (?, ?, ?, '', '')",
            ("[]", key, json.dumps(actions)),
        )
        return cur.lastrowid


def bare_db(tmp_path):
    """A money.db with the shipped categories, rules and tag taken out.

    The category and tag tests count rows, and a fresh database is seeded.
    """
    db_path = tmp_path / "money.db"
    cs.init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM transaction_rules_v2 WHERE origin = 'seed'")
        conn.execute("DELETE FROM money_categories")
        conn.execute("DELETE FROM money_tags")
        conn.commit()
    return db_path


class TestCategoryCrud:
    def test_create_read_update_delete(self, tmp_path):
        db_path = bare_db(tmp_path)
        created = cs.create_category(db_path, **SOFTWARE)
        assert created["id"] > 0
        assert created["label"] == "Business › Software"
        assert created["origin"] == "user"
        assert created["archived"] is False
        assert created["ledger_accounts"] == {}
        assert created["rule_count"] == 0
        assert cs.get_category(db_path, created["id"]) == created

        updated = cs.update_category(
            db_path, created["id"], account="Expenses:Software", note="saas",
        )
        assert updated["account"] == "Expenses:Software"
        assert updated["note"] == "saas"
        assert updated["name"] == "Software"

        assert cs.delete_category(db_path, created["id"]) is True
        assert cs.delete_category(db_path, created["id"]) is False
        assert cs.get_category(db_path, created["id"]) is None

    def test_an_unknown_id_reads_as_absent(self, tmp_path):
        db_path = bare_db(tmp_path)
        cs.init_db(db_path)
        assert cs.get_category(db_path, 999) is None
        assert cs.update_category(db_path, 999, note="x") is None
        assert cs.archive_category(db_path, 999) is None
        assert cs.set_category_ledger_account(db_path, 999, "biz", "Expenses:X") is None

    def test_group_and_name_are_unique_without_case_naming_the_id(self, tmp_path):
        db_path = bare_db(tmp_path)
        first = cs.create_category(db_path, **SOFTWARE)
        with pytest.raises(ValueError) as exc:
            cs.create_category(
                db_path, **{**SOFTWARE, "name": "SOFTWARE", "group_name": "business"},
            )
        assert f"(id {first['id']})" in str(exc.value)
        assert exc.value.field == "name"
        assert "SOFTWARE" not in str(exc.value)

    def test_the_same_name_in_another_group_is_another_category(self, tmp_path):
        db_path = bare_db(tmp_path)
        cs.create_category(db_path, **SOFTWARE)
        other = cs.create_category(db_path, **{**SOFTWARE, "group_name": "Home"})
        assert other["label"] == "Home › Software"

    def test_an_update_onto_another_categorys_name_is_refused(self, tmp_path):
        db_path = bare_db(tmp_path)
        first = cs.create_category(db_path, **SOFTWARE)
        second = cs.create_category(db_path, **{**SOFTWARE, "name": "Hosting"})
        with pytest.raises(ValueError, match=f"id {first['id']}"):
            cs.update_category(db_path, second["id"], name="software")
        # Its own name is not a clash with itself.
        assert cs.update_category(db_path, first["id"], name="Software")["id"] == first["id"]

    def test_validation_runs_before_any_write(self, tmp_path):
        db_path = bare_db(tmp_path)
        with pytest.raises(cs.InvalidAccountError):
            cs.create_category(db_path, **{**SOFTWARE, "account": "bad"})
        assert cs.list_categories(db_path) == []
        created = cs.create_category(db_path, **SOFTWARE)
        with pytest.raises(ValueError):
            cs.update_category(db_path, created["id"], kind="asset")
        assert cs.get_category(db_path, created["id"])["kind"] == "expense"

    def test_origin_cannot_be_set_by_a_caller(self, tmp_path):
        db_path = bare_db(tmp_path)
        with pytest.raises(ValueError, match="unknown category field"):
            cs.create_category(db_path, **SOFTWARE, origin="seed")

    def test_archive_hides_from_the_unarchived_list_and_stays_resolvable(self, tmp_path):
        db_path = bare_db(tmp_path)
        created = cs.create_category(db_path, **SOFTWARE)
        assert cs.archive_category(db_path, created["id"])["archived"] is True
        assert cs.list_categories(db_path, include_archived=False) == []
        assert [c["id"] for c in cs.list_categories(db_path)] == [created["id"]]
        assert cs.load_categories(db_path)[created["id"]].archived is True
        assert cs.archive_category(db_path, created["id"], archived=False)["archived"] is False

    def test_the_list_is_grouped_then_sorted(self, tmp_path):
        db_path = bare_db(tmp_path)
        cs.create_category(db_path, name="Rent", group_name="Housing", kind="expense",
                           account="Expenses:Housing:Rent")
        cs.create_category(db_path, name="Fees", group_name="", kind="expense",
                           account="Expenses:Fees")
        cs.create_category(db_path, name="Internet", group_name="housing", kind="expense",
                           account="Expenses:Housing:Internet")
        cs.create_category(db_path, name="Hosting", group_name="Housing", kind="expense",
                           account="Expenses:Housing:Hosting", sort=-1)
        assert [c["label"] for c in cs.list_categories(db_path)] == [
            "Fees", "Housing › Hosting", "housing › Internet", "Housing › Rent",
        ]


class TestCategoryLedgerAccounts:
    def test_set_replace_and_clear_one_ledger(self, tmp_path):
        db_path = bare_db(tmp_path)
        created = cs.create_category(db_path, **SOFTWARE)
        got = cs.set_category_ledger_account(
            db_path, created["id"], "Business", "Expenses:Biz:Software",
        )
        assert got["ledger_accounts"] == {"business": "Expenses:Biz:Software"}
        got = cs.set_category_ledger_account(
            db_path, created["id"], "business", "Expenses:Biz:Tools",
        )
        assert got["ledger_accounts"] == {"business": "Expenses:Biz:Tools"}
        got = cs.set_category_ledger_account(db_path, created["id"], "BUSINESS", None)
        assert got["ledger_accounts"] == {}

    def test_a_bad_account_or_ledger_is_refused(self, tmp_path):
        db_path = bare_db(tmp_path)
        created = cs.create_category(db_path, **SOFTWARE)
        with pytest.raises(cs.InvalidAccountError):
            cs.set_category_ledger_account(db_path, created["id"], "biz", "nope")
        with pytest.raises(ValueError):
            cs.set_category_ledger_account(db_path, created["id"], "  ", "Expenses:X")

    def test_create_and_update_carry_the_whole_map(self, tmp_path):
        db_path = bare_db(tmp_path)
        created = cs.create_category(
            db_path, **SOFTWARE, ledger_accounts={"Business": "Expenses:Biz:Software"},
        )
        assert created["ledger_accounts"] == {"business": "Expenses:Biz:Software"}
        updated = cs.update_category(
            db_path, created["id"], ledger_accounts={"home": "Expenses:Home:Software"},
        )
        assert updated["ledger_accounts"] == {"home": "Expenses:Home:Software"}
        # Absent means leave it alone.
        assert cs.update_category(db_path, created["id"], note="x")["ledger_accounts"] == {
            "home": "Expenses:Home:Software",
        }

    def test_load_categories_feeds_account_for(self, tmp_path):
        from istota.money.core.categories import account_for

        db_path = bare_db(tmp_path)
        created = cs.create_category(
            db_path, **SOFTWARE, ledger_accounts={"business": "Expenses:Biz:Software"},
        )
        loaded = cs.load_categories(db_path)[created["id"]]
        assert account_for(loaded, "Business") == "Expenses:Biz:Software"
        assert account_for(loaded, "household") == "Expenses:Business:Software"

    def test_deleting_a_category_takes_its_ledger_accounts(self, tmp_path):
        db_path = bare_db(tmp_path)
        created = cs.create_category(
            db_path, **SOFTWARE, ledger_accounts={"business": "Expenses:Biz:Software"},
        )
        cs.delete_category(db_path, created["id"])
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM category_ledger_accounts",
            ).fetchone()[0] == 0


class TestTagCrud:
    def test_create_read_update_delete(self, tmp_path):
        db_path = bare_db(tmp_path)
        created = cs.create_tag(db_path, name="Business", description="consulting")
        assert created["name"] == "business"
        assert created["color"] == "neutral"
        assert created["origin"] == "user"
        assert created["rule_count"] == 0
        assert cs.get_tag(db_path, created["id"]) == created
        updated = cs.update_tag(db_path, created["id"], color="info", archived=True)
        assert updated["color"] == "info"
        assert updated["archived"] is True
        assert updated["description"] == "consulting"
        assert cs.list_tags(db_path, include_archived=False) == []
        assert cs.delete_tag(db_path, created["id"]) is True
        assert cs.delete_tag(db_path, created["id"]) is False

    def test_a_duplicate_name_is_refused_naming_the_id(self, tmp_path):
        db_path = bare_db(tmp_path)
        first = cs.create_tag(db_path, name="business")
        with pytest.raises(ValueError, match=f"id {first['id']}") as exc:
            cs.create_tag(db_path, name="BUSINESS")
        assert exc.value.field == "name"

    def test_an_unknown_id_reads_as_absent(self, tmp_path):
        db_path = bare_db(tmp_path)
        cs.init_db(db_path)
        assert cs.get_tag(db_path, 5) is None
        assert cs.update_tag(db_path, 5, color="info") is None
        assert cs.delete_tag(db_path, 5) is False

    def test_ensure_tags_creates_only_what_is_missing(self, tmp_path):
        db_path = bare_db(tmp_path)
        existing = cs.create_tag(db_path, name="business", color="info")
        assert cs.ensure_tags(db_path, ["Business", "travel", "travel"]) == [
            "business", "travel",
        ]
        tags = {t["name"]: t for t in cs.list_tags(db_path)}
        assert set(tags) == {"business", "travel"}
        assert tags["business"]["id"] == existing["id"]
        assert tags["business"]["color"] == "info"
        assert tags["travel"]["origin"] == "user"

    def test_ensure_tags_refuses_a_bad_name_and_writes_nothing(self, tmp_path):
        db_path = bare_db(tmp_path)
        with pytest.raises(ValueError):
            cs.ensure_tags(db_path, ["fine", "not fine"])
        assert cs.list_tags(db_path) == []


class TestReferencedCategoriesAndTags:
    """A delete is refused while a v2 rule names the row.

    The rules table arrives with the v2 store; until then nothing can name a
    category or a tag, and the reference check answers none.
    """

    def test_a_row_no_rule_names_can_be_deleted(self, tmp_path):
        db_path = bare_db(tmp_path)
        category = cs.create_category(db_path, **SOFTWARE)
        tag = cs.create_tag(db_path, name="business")
        assert cs.delete_category(db_path, category["id"]) is True
        assert cs.delete_tag(db_path, tag["id"]) is True

    def test_a_referenced_category_cannot_be_deleted_only_archived(self, tmp_path):
        db_path = bare_db(tmp_path)
        category = cs.create_category(db_path, **SOFTWARE)
        make_rules_v2_table(db_path)
        rule_a = insert_rule_v2(
            db_path, [{"type": "category", "category_id": category["id"]}], key="a",
        )
        rule_b = insert_rule_v2(
            db_path,
            [{"type": "rename", "payee": "X"},
             {"type": "category", "category_id": category["id"]}],
            key="b",
        )
        insert_rule_v2(db_path, [{"type": "category", "category_id": 999}], key="c")
        with pytest.raises(cs.InUseError) as exc:
            cs.delete_category(db_path, category["id"])
        assert exc.value.rule_ids == [rule_a, rule_b]
        assert str(exc.value) == "used by 2 rules"
        assert cs.get_category(db_path, category["id"])["rule_count"] == 2
        assert cs.archive_category(db_path, category["id"])["archived"] is True

    def test_a_referenced_tag_cannot_be_deleted(self, tmp_path):
        db_path = bare_db(tmp_path)
        tag = cs.create_tag(db_path, name="business")
        make_rules_v2_table(db_path)
        rule = insert_rule_v2(
            db_path, [{"type": "tags", "add": ["travel", "business"]}], key="a",
        )
        insert_rule_v2(db_path, [{"type": "tags", "add": ["travel"]}], key="b")
        with pytest.raises(cs.InUseError) as exc:
            cs.delete_tag(db_path, tag["id"])
        assert exc.value.rule_ids == [rule]
        assert str(exc.value) == "used by 1 rule"
        assert cs.update_tag(db_path, tag["id"], archived=True)["archived"] is True

    def test_a_rename_rewrites_the_rules_that_add_the_tag(self, tmp_path):
        db_path = bare_db(tmp_path)
        tag = cs.create_tag(db_path, name="business")
        make_rules_v2_table(db_path)
        rule = insert_rule_v2(
            db_path,
            [{"type": "rename", "payee": "Shop"},
             {"type": "tags", "add": ["travel", "Business"]}],
            key="a",
        )
        other = insert_rule_v2(db_path, [{"type": "tags", "add": ["travel"]}], key="b")
        renamed = cs.update_tag(db_path, tag["id"], name="consulting")
        assert renamed["name"] == "consulting"
        assert renamed["rule_count"] == 1
        with sqlite3.connect(db_path) as conn:
            stored = {
                row[0]: json.loads(row[1]) for row in conn.execute(
                    "SELECT id, actions_json FROM transaction_rules_v2"
                )
            }
        assert stored[rule] == [
            {"type": "rename", "payee": "Shop"},
            {"type": "tags", "add": ["travel", "consulting"]},
        ]
        assert stored[other] == [{"type": "tags", "add": ["travel"]}]

    def test_a_rename_onto_another_tags_name_changes_nothing(self, tmp_path):
        db_path = bare_db(tmp_path)
        tag = cs.create_tag(db_path, name="business")
        cs.create_tag(db_path, name="travel")
        make_rules_v2_table(db_path)
        rule = insert_rule_v2(db_path, [{"type": "tags", "add": ["business"]}], key="a")
        with pytest.raises(ValueError) as exc:
            cs.update_tag(db_path, tag["id"], name="travel")
        assert exc.value.field == "name"
        assert cs.get_tag(db_path, tag["id"])["name"] == "business"
        with sqlite3.connect(db_path) as conn:
            actions = conn.execute(
                "SELECT actions_json FROM transaction_rules_v2 WHERE id = ?", (rule,),
            ).fetchone()[0]
        assert json.loads(actions) == [{"type": "tags", "add": ["business"]}]

    def test_a_malformed_actions_row_is_not_a_reference(self, tmp_path):
        db_path = bare_db(tmp_path)
        category = cs.create_category(db_path, **SOFTWARE)
        make_rules_v2_table(db_path)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO transaction_rules_v2(conditions_json, conditions_key, "
                "actions_json, created_at, updated_at) VALUES ('[]', 'k', 'not json', '', '')",
            )
        assert cs.delete_category(db_path, category["id"]) is True


class TestSplitPartReferences:
    """A split action's parts name categories and tags as the other actions do."""

    def _split_rule(self, db_path, category_id, *, key="a", tags=("business",)):
        return insert_rule_v2(db_path, [{"type": "split", "parts": [
            {"percent": "50", "tags": list(tags)},
            {"rest": True, "category_id": category_id},
        ]}], key=key)

    def test_a_category_a_split_part_names_cannot_be_deleted(self, tmp_path):
        db_path = bare_db(tmp_path)
        category = cs.create_category(db_path, **SOFTWARE)
        rule = self._split_rule(db_path, category["id"])
        with pytest.raises(cs.InUseError) as exc:
            cs.delete_category(db_path, category["id"])
        assert exc.value.rule_ids == [rule]
        assert cs.get_category(db_path, category["id"])["rule_count"] == 1

    def test_a_tag_a_split_part_adds_cannot_be_deleted(self, tmp_path):
        db_path = bare_db(tmp_path)
        tag = cs.create_tag(db_path, name="business")
        # One rule naming the tag twice, in a tags action and a part, counts once.
        rule = insert_rule_v2(db_path, [
            {"type": "tags", "add": ["business"]},
            {"type": "split", "parts": [
                {"percent": "50", "tags": ["business"]}, {"rest": True},
            ]},
        ], key="a")
        with pytest.raises(cs.InUseError) as exc:
            cs.delete_tag(db_path, tag["id"])
        assert exc.value.rule_ids == [rule]
        assert cs.get_tag(db_path, tag["id"])["rule_count"] == 1

    def test_saving_a_split_rule_creates_its_part_tags(self, tmp_path):
        db_path = tmp_path / "money.db"
        rule = cs.create_transaction_rule(db_path, **{
            **V2_RULE, "actions": [{"type": "split", "parts": [
                {"percent": "50", "tags": ["Studio-Work"]}, {"rest": True},
            ]}],
        })
        studio = next(t for t in cs.list_tags(db_path) if t["name"] == "studio-work")
        assert studio["origin"] == "user"
        assert studio["rule_count"] == 1
        cs.update_transaction_rule(db_path, rule["id"], **{
            **V2_RULE, "actions": [{"type": "split", "parts": [
                {"percent": "50"}, {"rest": True, "tags": ["travel"]},
            ]}],
        })
        assert {"studio-work", "travel"} <= {t["name"] for t in cs.list_tags(db_path)}

    def test_a_rename_rewrites_split_parts_in_rules_and_rows(self, tmp_path):
        from istota.money import db as money_db

        db_path = bare_db(tmp_path)
        money_db.init_db(db_path)
        tag = cs.create_tag(db_path, name="business")
        rule = self._split_rule(db_path, 7, tags=("travel", "business"))
        split = json.dumps([
            {"percent": "50", "tags": ["business"]}, {"rest": True, "tags": ["travel"]},
        ])
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO money_import_batches(id, source, sha256, state, created_at)"
                " VALUES (1, 'standard-csv', 'x', 'committed', '')",
            )
            for txn_id, splits_json in ((1, split), (2, "not json"), (3, "[]")):
                conn.execute(
                    "INSERT INTO money_transactions(id, batch_id, source, source_account,"
                    " txn_date, amount, description, fingerprint, occurrence, splits_json,"
                    " created_at, updated_at) VALUES (?, 1, 'standard-csv', 'a',"
                    " '2026-12-01', '-80.00', 'Phone', ?, 0, ?, 'then', 'then')",
                    (txn_id, f"f{txn_id}", splits_json),
                )

        cs.update_tag(db_path, tag["id"], name="studio-work")

        with sqlite3.connect(db_path) as conn:
            actions = json.loads(conn.execute(
                "SELECT actions_json FROM transaction_rules_v2 WHERE id = ?", (rule,),
            ).fetchone()[0])
            rows = dict(conn.execute(
                "SELECT id, splits_json || ' ' || updated_at FROM money_transactions",
            ).fetchall())
        assert actions[0]["parts"][0]["tags"] == ["travel", "studio-work"]
        renamed, stamp = rows[1].rsplit(" ", 1)
        assert json.loads(renamed) == [
            {"percent": "50", "tags": ["studio-work"]}, {"rest": True, "tags": ["travel"]},
        ]
        assert stamp != "then"
        # A hand-edited value and an unsplit row are left as they were.
        assert rows[2] == "not json then"
        assert rows[3] == "[] then"


# =============================================================================
# Ledger routes and import accounts
# =============================================================================


HOUSEHOLD_ALL = {"ledger": "Household", "takes": "all"}
STUDIO_TAGGED = {
    "ledger": "Studio", "takes": "tagged", "tag": "business",
    "default_contra": "Equity:Owner-Contributions",
}


def routes_db(tmp_path):
    """A fresh money.db: the seed gives it the `business` tag routes name."""
    db_path = tmp_path / "money.db"
    cs.init_db(db_path)
    return db_path


class TestLedgerRoutes:
    def test_a_fresh_database_has_no_routes(self, tmp_path):
        assert cs.list_ledger_routes(routes_db(tmp_path)) == []

    def test_replace_stores_the_list_in_order_with_defaults(self, tmp_path):
        db_path = routes_db(tmp_path)
        stored = cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL, STUDIO_TAGGED])
        assert stored == [
            {"ledger": "household", "takes": "all", "tag": "",
             "default_contra": "", "hold_model_routing": True, "archived_at": None,
             "books_from": None, "adopts_profile": ""},
            {"ledger": "studio", "takes": "tagged", "tag": "business",
             "default_contra": "Equity:Owner-Contributions",
             "hold_model_routing": True, "archived_at": None,
             "books_from": None, "adopts_profile": ""},
        ]
        assert cs.list_ledger_routes(db_path) == stored

    def test_replace_is_the_whole_list_of_routes_and_leaves_the_order_alone(
        self, tmp_path,
    ):
        db_path = routes_db(tmp_path)
        cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL, STUDIO_TAGGED])
        cs.replace_ledger_routes(
            db_path, [{**STUDIO_TAGGED, "hold_model_routing": False}, HOUSEHOLD_ALL],
        )
        listed = cs.list_ledger_routes(db_path)
        # The order is the ledger order, written by `set_ledger_order`, not
        # by the order a route list happens to arrive in.
        assert [r["ledger"] for r in listed] == ["household", "studio"]
        assert listed[1]["hold_model_routing"] is False
        assert cs.replace_ledger_routes(db_path, []) == []
        assert cs.list_ledger_routes(db_path) == []
        # A ledger left out takes nothing; its settings row stays.
        assert [(r["ledger"], r["takes"]) for r in cs.list_ledger_settings(db_path)] == [
            ("household", "none"), ("studio", "none"),
        ]

    def test_takes_none_is_stored_and_is_not_a_route(self, tmp_path):
        db_path = routes_db(tmp_path)
        assert cs.replace_ledger_routes(
            db_path, [{"ledger": "Studio", "takes": "none"}],
        ) == []
        (row,) = cs.list_ledger_settings(db_path)
        assert row["ledger"] == "studio" and row["takes"] == "none"

    @pytest.mark.parametrize("routes, field", [
        ([{**STUDIO_TAGGED, "tag": ""}], "routes[0].tag"),
        ([{k: v for k, v in STUDIO_TAGGED.items() if k != "tag"}], "routes[0].tag"),
        ([{**STUDIO_TAGGED, "default_contra": ""}], "routes[0].default_contra"),
        ([{**STUDIO_TAGGED, "tag": "nosuchtag"}], "routes[0].tag"),
        ([{**HOUSEHOLD_ALL, "tag": "business"}], "routes[0].tag"),
        ([{"ledger": "studio", "takes": "none", "tag": "business"}], "routes[0].tag"),
        ([{**HOUSEHOLD_ALL, "archived_at": "2026-12-01"}], "routes[0]"),
        ([HOUSEHOLD_ALL, {**HOUSEHOLD_ALL, "ledger": "HOUSEHOLD"}], "routes[1].ledger"),
        ([{**HOUSEHOLD_ALL, "takes": "some"}], "routes[0].takes"),
        ([{**HOUSEHOLD_ALL, "ledger": ""}], "routes[0].ledger"),
        ([{**HOUSEHOLD_ALL, "default_contra": "not an account"}],
         "routes[0].default_contra"),
        ([{**STUDIO_TAGGED, "hold_model_routing": "false"}],
         "routes[0].hold_model_routing"),
        ([{**HOUSEHOLD_ALL, "sort": 3}], "routes[0]"),
        (["household"], "routes[0]"),
    ])
    def test_a_bad_route_is_refused_with_its_path_and_nothing_is_written(
        self, tmp_path, routes, field,
    ):
        db_path = routes_db(tmp_path)
        cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL])
        with pytest.raises(ValueError) as exc:
            cs.replace_ledger_routes(db_path, routes)
        assert exc.value.field == field
        assert [r["ledger"] for r in cs.list_ledger_routes(db_path)] == ["household"]

    def test_the_list_itself_must_be_a_list(self, tmp_path):
        with pytest.raises(ValueError) as exc:
            cs.replace_ledger_routes(routes_db(tmp_path), {"ledger": "household"})
        assert exc.value.field == "routes"

    def test_an_archived_tag_still_routes(self, tmp_path):
        db_path = routes_db(tmp_path)
        business = next(t for t in cs.list_tags(db_path) if t["name"] == "business")
        cs.update_tag(db_path, business["id"], archived=True)
        assert cs.replace_ledger_routes(db_path, [STUDIO_TAGGED])[0]["tag"] == "business"

    def test_known_ledgers_refuse_a_new_ledger_and_keep_a_stored_one(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL, STUDIO_TAGGED])
        with pytest.raises(ValueError) as exc:
            cs.replace_ledger_routes(
                db_path, [HOUSEHOLD_ALL, {**STUDIO_TAGGED, "ledger": "elsewhere"}],
                known_ledgers=["Household"],
            )
        assert exc.value.field == "routes[1].ledger"
        # Studio is gone from the user's ledgers but already routed: editing
        # another route must not force it out of the list.
        stored = cs.replace_ledger_routes(
            db_path, [{**HOUSEHOLD_ALL, "default_contra": "Assets:Bank:Checking"},
                      STUDIO_TAGGED],
            known_ledgers=["Household"],
        )
        assert [r["ledger"] for r in stored] == ["household", "studio"]

    def test_a_tag_a_route_names_cannot_be_deleted_and_a_rename_moves_the_route(
        self, tmp_path,
    ):
        db_path = routes_db(tmp_path)
        cs.replace_ledger_routes(db_path, [STUDIO_TAGGED])
        business = next(t for t in cs.list_tags(db_path) if t["name"] == "business")
        with pytest.raises(cs.InUseError) as exc:
            cs.delete_tag(db_path, business["id"])
        assert exc.value.ledgers == ["studio"]
        assert exc.value.rule_ids == []
        assert str(exc.value) == "used by the studio ledger route"
        assert cs.update_tag(db_path, business["id"], color="info")["color"] == "info"
        cs.update_tag(db_path, business["id"], name="biz")
        assert cs.list_ledger_routes(db_path)[0]["tag"] == "biz"


def _ledger(name, filename=None):
    return {"name": name, "path": f"/ledgers/{filename or name}.beancount"}


def _names(ledgers):
    return [entry["name"] for entry in ledgers]


def _book(db_path, ledger, state, txn_id=1):
    """A `money_bookings` row, as Stage 4's booking writes them."""
    from istota.money import db as money_db

    money_db.init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO money_bookings(transaction_id, ledger, state, updated_at) "
            "VALUES (?, ?, ?, '2026-12-12T00:00:00Z')",
            (txn_id, ledger, state),
        )


class TestLedgerSettingsColumn:
    def test_archived_at_is_added_to_a_database_made_before_it(self, tmp_path):
        db_path = tmp_path / "money.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE ledger_routes (ledger TEXT PRIMARY KEY, takes TEXT NOT NULL, "
                "tag TEXT NOT NULL DEFAULT '', default_contra TEXT NOT NULL DEFAULT '', "
                "hold_model_routing INTEGER NOT NULL DEFAULT 1, sort INTEGER NOT NULL DEFAULT 0)",
            )
            conn.execute("INSERT INTO ledger_routes(ledger, takes) VALUES ('household', 'all')")
        cs.init_db(db_path)
        assert cs.list_ledger_routes(db_path) == [{
            "ledger": "household", "takes": "all", "tag": "", "default_contra": "",
            "hold_model_routing": True, "archived_at": None,
            "books_from": None, "adopts_profile": "",
        }]


class TestOrderLedgers:
    LEDGERS = [_ledger("alpha"), _ledger("beta"), _ledger("gamma")]

    def test_with_no_rows_the_order_is_by_filename(self, tmp_path):
        db_path = routes_db(tmp_path)
        shuffled = [_ledger("gamma"), _ledger("alpha"), _ledger("beta")]
        assert _names(cs.order_ledgers(db_path, shuffled)) == ["alpha", "beta", "gamma"]

    def test_rows_come_first_by_sort_then_the_rest_by_filename(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.set_ledger_order(db_path, ["gamma", "alpha", "beta"],
                            known_ledgers=["alpha", "beta", "gamma"])
        assert _names(cs.order_ledgers(db_path, self.LEDGERS)) == ["gamma", "alpha", "beta"]

    def test_mixed_rows_and_no_rows(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.set_ledger_order(db_path, ["gamma"], known_ledgers=["gamma"])
        ordered = cs.order_ledgers(db_path, [*self.LEDGERS, _ledger("Delta")])
        assert _names(ordered) == ["gamma", "Delta", "alpha", "beta"]

    def test_equal_sorts_fall_back_to_the_name(self, tmp_path):
        db_path = routes_db(tmp_path)
        with sqlite3.connect(db_path) as conn:
            conn.execute("INSERT INTO ledger_routes(ledger, takes, sort) VALUES ('beta', 'none', 0)")
            conn.execute("INSERT INTO ledger_routes(ledger, takes, sort) VALUES ('alpha', 'none', 0)")
        assert _names(cs.order_ledgers(db_path, self.LEDGERS)) == ["alpha", "beta", "gamma"]

    def test_archived_ledgers_go_last_so_the_first_is_the_default(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.archive_ledger(db_path, "alpha", known_ledgers=["alpha", "beta", "gamma"])
        assert _names(cs.order_ledgers(db_path, self.LEDGERS)) == ["beta", "gamma", "alpha"]

    def test_the_entries_are_the_callers_own(self, tmp_path):
        db_path = routes_db(tmp_path)
        ordered = cs.order_ledgers(db_path, self.LEDGERS)
        assert all(a is b for a, b in zip(ordered, self.LEDGERS))


class TestSetLedgerOrder:
    KNOWN = ["household", "studio", "archive2019"]

    def test_writing_an_order_creates_rows_that_take_nothing(self, tmp_path):
        db_path = routes_db(tmp_path)
        assert cs.set_ledger_order(
            db_path, ["Studio", "household", "archive2019"], known_ledgers=self.KNOWN,
        ) == ["studio", "household", "archive2019"]
        assert cs.list_ledger_routes(db_path) == []
        assert [(r["ledger"], r["takes"], r["sort"]) for r in cs.list_ledger_settings(db_path)] == [
            ("studio", "none", 0), ("household", "none", 1), ("archive2019", "none", 2),
        ]

    def test_an_order_keeps_each_rows_route(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL, STUDIO_TAGGED])
        cs.set_ledger_order(
            db_path, ["studio", "household", "archive2019"], known_ledgers=self.KNOWN,
        )
        assert [(r["ledger"], r["takes"]) for r in cs.list_ledger_routes(db_path)] == [
            ("studio", "tagged"), ("household", "all"),
        ]

    @pytest.mark.parametrize("order, field", [
        (["household", "studio"], "ledgers"),
        (["household", "studio", "archive2019", "studio"], "ledgers[3]"),
        (["household", "studio", "archive2019", "elsewhere"], "ledgers[3]"),
        (["household", "studio", 3], "ledgers[2]"),
        ("household", "ledgers"),
    ])
    def test_a_list_missing_repeating_or_naming_an_unknown_ledger_is_refused(
        self, tmp_path, order, field,
    ):
        db_path = routes_db(tmp_path)
        with pytest.raises(ValueError) as exc:
            cs.set_ledger_order(db_path, order, known_ledgers=self.KNOWN)
        assert exc.value.field == field
        assert cs.list_ledger_settings(db_path) == []

    def test_an_archived_ledger_is_not_ordered(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.archive_ledger(db_path, "archive2019", known_ledgers=self.KNOWN)
        with pytest.raises(ValueError) as exc:
            cs.set_ledger_order(db_path, ["studio", "household", "archive2019"],
                                known_ledgers=self.KNOWN)
        assert exc.value.field == "ledgers[2]"
        cs.set_ledger_order(db_path, ["studio", "household"], known_ledgers=self.KNOWN)
        ledgers = [_ledger(n) for n in self.KNOWN]
        assert _names(cs.order_ledgers(db_path, ledgers)) == [
            "studio", "household", "archive2019",
        ]


class TestTakesNoneAndTheFallback:
    def test_rows_that_take_nothing_leave_the_first_ledger_taking_everything(self, tmp_path):
        from istota.money.core import intake

        db_path = routes_db(tmp_path)
        cs.set_ledger_order(db_path, ["studio", "household"],
                            known_ledgers=["household", "studio"])
        rows = cs.list_ledger_settings(db_path)
        ordered = _names(cs.order_ledgers(db_path, [_ledger("household"), _ledger("studio")]))
        assert [r["ledger"] for r in intake.effective_routes(rows, ordered)] == ["studio"]
        assert intake.household_ledger(rows, ordered) == "studio"

    def test_an_archived_route_is_left_out_and_the_fallback_skips_archived_ledgers(
        self, tmp_path,
    ):
        from istota.money.core import intake

        db_path = routes_db(tmp_path)
        known = ["household", "studio"]
        cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL, STUDIO_TAGGED], known_ledgers=known)
        cs.archive_ledger(db_path, "studio", known_ledgers=known)
        rows = cs.list_ledger_settings(db_path)
        assert [r["ledger"] for r in intake.effective_routes(rows, known)] == ["household"]

        cs.unarchive_ledger(db_path, "studio", known_ledgers=known)
        cs.replace_ledger_routes(db_path, [], known_ledgers=known)
        cs.archive_ledger(db_path, "household", known_ledgers=known)
        rows = cs.list_ledger_settings(db_path)
        # Nothing routes, so the first ledger not archived takes everything,
        # whatever order the caller passed the names in.
        assert [r["ledger"] for r in intake.effective_routes(rows, known)] == ["studio"]


class TestArchiveLedger:
    KNOWN = ["household", "studio"]

    def test_archive_and_unarchive_keep_the_row_and_its_route(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL, STUDIO_TAGGED], known_ledgers=self.KNOWN)
        row = cs.archive_ledger(db_path, "Studio", known_ledgers=self.KNOWN)
        assert row["ledger"] == "studio" and row["archived_at"]
        assert cs.archived_ledgers(db_path) == {"studio"}
        studio = next(r for r in cs.list_ledger_routes(db_path) if r["ledger"] == "studio")
        assert studio["takes"] == "tagged" and studio["archived_at"] == row["archived_at"]
        # Archiving again keeps the first date.
        assert cs.archive_ledger(db_path, "studio", known_ledgers=self.KNOWN) == row
        assert cs.unarchive_ledger(db_path, "studio", known_ledgers=self.KNOWN)["archived_at"] is None
        assert cs.archived_ledgers(db_path) == set()
        assert next(
            r for r in cs.list_ledger_routes(db_path) if r["ledger"] == "studio"
        )["takes"] == "tagged"

    def test_an_unknown_ledger_is_refused(self, tmp_path):
        db_path = routes_db(tmp_path)
        with pytest.raises(cs.UnknownLedgerError):
            cs.archive_ledger(db_path, "elsewhere", known_ledgers=self.KNOWN)
        with pytest.raises(cs.UnknownLedgerError):
            cs.unarchive_ledger(db_path, "elsewhere", known_ledgers=self.KNOWN)

    def test_archiving_a_ledger_with_no_row_keeps_the_order(self, tmp_path):
        db_path = routes_db(tmp_path)
        known = ["alpha", "beta", "gamma"]
        cs.archive_ledger(db_path, "alpha", known_ledgers=known)
        ledgers = [_ledger(n) for n in known]
        assert _names(cs.order_ledgers(db_path, ledgers)) == ["beta", "gamma", "alpha"]
        cs.unarchive_ledger(db_path, "alpha", known_ledgers=known)
        assert _names(cs.order_ledgers(db_path, ledgers)) == known

    def _refused(self, db_path, name="studio", known=None):
        with pytest.raises(cs.LedgerInUseError) as exc:
            cs.archive_ledger(db_path, name, known_ledgers=known or self.KNOWN)
        assert cs.archived_ledgers(db_path) == set()
        return exc.value.references

    def test_refused_while_a_monarch_profile_books_into_it(self, tmp_path):
        db_path = routes_db(tmp_path)
        with sqlite3.connect(db_path) as conn:
            conn.execute("INSERT INTO monarch_profiles(name, ledger) VALUES ('biz', 'Studio')")
        assert self._refused(db_path) == [{"kind": "monarch_profile", "name": "biz"}]

    def test_refused_while_a_company_detects_payments_in_it(self, tmp_path):
        db_path = routes_db(tmp_path)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO invoicing_companies(key, name, payment_detection_ledger) "
                "VALUES ('acme', 'Acme', 'STUDIO')",
            )
        assert self._refused(db_path) == [{"kind": "payment_detection", "company": "acme"}]

    @pytest.mark.parametrize("state", ["booked", "held"])
    def test_refused_while_an_import_booking_is_booked_or_held(self, tmp_path, state):
        db_path = routes_db(tmp_path)
        _book(db_path, "studio", state)
        assert self._refused(db_path) == [{"kind": "bookings", "count": 1}]

    @pytest.mark.parametrize("state", ["removed", "diverged"])
    def test_a_removed_or_diverged_booking_does_not_block(self, tmp_path, state):
        db_path = routes_db(tmp_path)
        _book(db_path, "studio", state)
        assert cs.archive_ledger(db_path, "studio", known_ledgers=self.KNOWN)["archived_at"]

    def test_refused_for_the_only_unarchived_ledger(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.archive_ledger(db_path, "studio", known_ledgers=self.KNOWN)
        with pytest.raises(cs.LedgerInUseError) as exc:
            cs.archive_ledger(db_path, "household", known_ledgers=self.KNOWN)
        assert exc.value.references == [{"kind": "only_ledger"}]
        assert cs.archived_ledgers(db_path) == {"studio"}
        assert self._refused(routes_db(tmp_path / "solo"), "solo", ["solo"]) == [
            {"kind": "only_ledger"},
        ]

    def test_every_reference_is_listed_at_once(self, tmp_path):
        db_path = routes_db(tmp_path)
        with sqlite3.connect(db_path) as conn:
            conn.execute("INSERT INTO monarch_profiles(name, ledger) VALUES ('biz', 'studio')")
        _book(db_path, "studio", "booked", txn_id=1)
        _book(db_path, "studio", "held", txn_id=2)
        with pytest.raises(cs.LedgerInUseError) as exc:
            cs.archive_ledger(db_path, "studio", known_ledgers=self.KNOWN)
        assert exc.value.references == [
            {"kind": "monarch_profile", "name": "biz"},
            {"kind": "bookings", "count": 2},
        ]
        assert "biz" in str(exc.value)

    def test_without_the_bookings_table_nothing_is_counted(self, tmp_path):
        db_path = routes_db(tmp_path)
        assert cs.ledger_references(db_path, "studio", known_ledgers=self.KNOWN) == []


class TestLedgerCutover:
    """`books_from` and `adopts_profile`: where a ledger's own imports start,
    and the legacy Monarch profile whose bookings it already holds."""

    def test_books_from_round_trips_through_the_route_list(self, tmp_path):
        db_path = routes_db(tmp_path)
        (stored,) = cs.replace_ledger_routes(
            db_path, [{**STUDIO_TAGGED, "books_from": "2026-12-01"}],
        )
        assert stored["books_from"] == "2026-12-01"
        # A list that leaves the key out (the page before it knew the field)
        # keeps it; null clears it.
        (kept,) = cs.replace_ledger_routes(
            db_path, [{**STUDIO_TAGGED, "hold_model_routing": False}],
        )
        assert (kept["books_from"], kept["hold_model_routing"]) == ("2026-12-01", False)
        (cleared,) = cs.replace_ledger_routes(db_path, [{**STUDIO_TAGGED, "books_from": None}])
        assert cleared["books_from"] is None

    @pytest.mark.parametrize("value", ["2026-13-01", "Dec 1", 20261201])
    def test_a_bad_books_from_is_refused_with_its_path(self, tmp_path, value):
        db_path = routes_db(tmp_path)
        with pytest.raises(ValueError) as exc:
            cs.replace_ledger_routes(db_path, [{**STUDIO_TAGGED, "books_from": value}])
        assert exc.value.field == "routes[0].books_from"
        assert cs.list_ledger_routes(db_path) == []

    def test_adopts_profile_is_not_a_route_list_field(self, tmp_path):
        db_path = routes_db(tmp_path)
        with pytest.raises(ValueError) as exc:
            cs.replace_ledger_routes(db_path, [{**STUDIO_TAGGED, "adopts_profile": "x"}])
        assert exc.value.field == "routes[0]"

    def test_set_ledger_cutover_round_trips_and_a_route_replace_keeps_it(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL, STUDIO_TAGGED])
        cs.upsert_monarch_profile(db_path, "studio-monarch", ledger="studio")
        route = cs.set_ledger_cutover(
            db_path, "Studio", books_from="2026-12-01", adopts_profile="studio-monarch",
        )
        assert (route["books_from"], route["adopts_profile"]) == ("2026-12-01", "studio-monarch")
        cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL, STUDIO_TAGGED])
        rows = {r["ledger"]: r for r in cs.list_ledger_routes(db_path)}
        assert (rows["studio"]["books_from"], rows["studio"]["adopts_profile"]) == (
            "2026-12-01", "studio-monarch",
        )
        assert (rows["household"]["books_from"], rows["household"]["adopts_profile"]) == (
            None, "",
        )

    @pytest.mark.parametrize("ledger, fields, field", [
        ("studio", {"books_from": "soon"}, "books_from"),
        ("studio", {"books_from": "2026-12-01", "adopts_profile": "nobody"}, "adopts_profile"),
    ])
    def test_set_ledger_cutover_refuses_bad_values(self, tmp_path, ledger, fields, field):
        db_path = routes_db(tmp_path)
        cs.replace_ledger_routes(db_path, [STUDIO_TAGGED])
        with pytest.raises(ValueError) as exc:
            cs.set_ledger_cutover(db_path, ledger, **fields)
        assert exc.value.field == field
        assert cs.list_ledger_routes(db_path)[0]["books_from"] is None

    def test_set_ledger_cutover_needs_a_route(self, tmp_path):
        with pytest.raises(cs.UnknownLedgerError):
            cs.set_ledger_cutover(routes_db(tmp_path), "studio", books_from="2026-12-01")

    def test_the_settings_carry_the_adopted_profiles_lookback(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL, STUDIO_TAGGED])
        cs.set_monarch_sync(db_path, lookback_days=14)
        cs.upsert_monarch_profile(db_path, "studio-monarch", ledger="studio", lookback_days=5)
        rows = {r["ledger"]: r for r in cs.list_ledger_settings(db_path)}
        assert rows["household"]["lookback_days"] == 14
        assert rows["studio"]["lookback_days"] == 14
        cs.set_ledger_cutover(
            db_path, "studio", books_from="2026-12-01", adopts_profile="studio-monarch",
        )
        rows = {r["ledger"]: r for r in cs.list_ledger_settings(db_path)}
        assert rows["studio"]["lookback_days"] == 5

    def test_the_columns_are_added_to_a_database_made_before_them(self, tmp_path):
        db_path = tmp_path / "money.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE ledger_routes (ledger TEXT PRIMARY KEY, takes TEXT NOT NULL, "
                "tag TEXT NOT NULL DEFAULT '', default_contra TEXT NOT NULL DEFAULT '', "
                "hold_model_routing INTEGER NOT NULL DEFAULT 1, sort INTEGER NOT NULL DEFAULT 0, "
                "archived_at TEXT)",
            )
            conn.execute("INSERT INTO ledger_routes(ledger, takes) VALUES ('household', 'all')")
        cs.init_db(db_path)
        (route,) = cs.list_ledger_routes(db_path)
        assert (route["books_from"], route["adopts_profile"]) == (None, "")

    def test_ledger_counts_know_the_legacy_and_excluded_states(self, tmp_path):
        db_path = routes_db(tmp_path)
        _book(db_path, "studio", "legacy", txn_id=1)
        _book(db_path, "studio", "excluded", txn_id=2)
        counts = cs.ledger_counts(db_path)["studio"]["bookings"]
        assert (counts["legacy"], counts["excluded"]) == (1, 1)


class TestReplaceRoutesKeepsLedgerSettings:
    KNOWN = ["household", "studio"]

    def test_archive_and_sort_survive_a_route_replace(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.set_ledger_order(db_path, ["studio", "household"], known_ledgers=self.KNOWN)
        cs.archive_ledger(db_path, "studio", known_ledgers=self.KNOWN)
        cs.replace_ledger_routes(db_path, [HOUSEHOLD_ALL, STUDIO_TAGGED], known_ledgers=self.KNOWN)
        rows = {r["ledger"]: r for r in cs.list_ledger_settings(db_path)}
        assert rows["studio"]["archived_at"] and rows["studio"]["sort"] == 0
        assert rows["household"]["sort"] == 1

    def test_a_first_route_for_a_later_ledger_does_not_move_the_default(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.replace_ledger_routes(db_path, [STUDIO_TAGGED], known_ledgers=self.KNOWN)
        ledgers = [_ledger("household"), _ledger("studio")]
        assert _names(cs.order_ledgers(db_path, ledgers)) == ["household", "studio"]


class TestPlaceNewLedger:
    def test_a_new_ledger_goes_last_and_the_default_stays(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.place_new_ledger(db_path, "accounts", known_ledgers=["main"])
        ledgers = [_ledger("accounts"), _ledger("main")]
        assert _names(cs.order_ledgers(db_path, ledgers)) == ["main", "accounts"]
        assert cs.list_ledger_routes(db_path) == []

    def test_a_name_reused_after_its_file_went_is_not_born_archived(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.archive_ledger(db_path, "old", known_ledgers=["main", "old"])
        cs.place_new_ledger(db_path, "old", known_ledgers=["main"])
        assert cs.archived_ledgers(db_path) == set()


class TestLedgerCounts:
    def test_counts_per_ledger(self, tmp_path):
        db_path = routes_db(tmp_path)
        with sqlite3.connect(db_path) as conn:
            conn.execute("INSERT INTO monarch_profiles(name, ledger) VALUES ('biz', 'Studio')")
            category_id = conn.execute("SELECT id FROM money_categories LIMIT 1").fetchone()[0]
            conn.execute(
                "INSERT INTO category_ledger_accounts(category_id, ledger, account) "
                "VALUES (?, 'studio', 'Expenses:Studio:Other')",
                (category_id,),
            )
        cs.create_import_account(
            db_path, **import_account(ledgers={"studio": "Equity:Owner-Contributions"}),
        )
        _book(db_path, "studio", "booked", txn_id=1)
        _book(db_path, "studio", "removed", txn_id=2)
        counts = cs.ledger_counts(db_path)
        assert counts["studio"] == {
            "monarch_profiles": 1, "import_accounts": 1, "category_overrides": 1,
            "bookings": {"booked": 1, "held": 0, "removed": 1, "diverged": 0,
                         "legacy": 0, "excluded": 0},
        }
        assert "household" not in counts
        fresh = tmp_path / "fresh"
        fresh.mkdir()
        assert cs.ledger_counts(routes_db(fresh)) == {}


CARD = "Everyday Card (Example Bank)"


def import_account(**overrides):
    fields = {
        "source": "fidelity-fullview-csv",
        "source_account": CARD,
        "label": "Everyday card",
        "ledgers": {"Household": "Liabilities:Example:Everyday"},
    }
    fields.update(overrides)
    return fields


class TestImportAccounts:
    def test_create_read_update_delete(self, tmp_path):
        db_path = routes_db(tmp_path)
        created = cs.create_import_account(db_path, **import_account(
            starts_on="2026-12-01", monarch_account="Everyday Card",
        ))
        assert created == {
            "id": created["id"],
            "source": "fidelity-fullview-csv",
            "source_account": CARD,
            "label": "Everyday card",
            "starts_on": "2026-12-01",
            "ends_on": None,
            "monarch_account": "Everyday Card",
            "enabled": True,
            "currency": "",
            "tags": [],
            "ledgers": {"household": "Liabilities:Example:Everyday"},
        }
        assert cs.get_import_account(db_path, created["id"]) == created
        assert cs.list_import_accounts(db_path) == [created]

        # A merge: `ledgers` absent keeps the map, present replaces it whole.
        renamed = cs.update_import_account(db_path, created["id"], label="Card")
        assert renamed["label"] == "Card"
        assert renamed["ledgers"] == created["ledgers"]
        remapped = cs.update_import_account(db_path, created["id"], ledgers={
            "studio": "Equity:Owner-Contributions",
        })
        assert remapped["ledgers"] == {"studio": "Equity:Owner-Contributions"}

        assert cs.delete_import_account(db_path, created["id"]) is True
        assert cs.delete_import_account(db_path, created["id"]) is False
        assert cs.list_import_accounts(db_path) == []
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM import_account_ledgers",
            ).fetchone()[0] == 0

    def test_an_unknown_id_reads_as_absent(self, tmp_path):
        db_path = routes_db(tmp_path)
        assert cs.get_import_account(db_path, 9) is None
        assert cs.update_import_account(db_path, 9, label="x") is None
        assert cs.delete_import_account(db_path, 9) is False

    def test_the_source_account_is_kept_verbatim(self, tmp_path):
        db_path = routes_db(tmp_path)
        created = cs.create_import_account(
            db_path, **import_account(source_account="Card  (Two Spaces Bank)"),
        )
        assert created["source_account"] == "Card  (Two Spaces Bank)"

    def test_defaults(self, tmp_path):
        db_path = routes_db(tmp_path)
        created = cs.create_import_account(
            db_path, source="fidelity-fullview-csv", source_account=CARD,
        )
        assert (created["label"], created["starts_on"], created["monarch_account"],
                created["enabled"], created["ledgers"]) == ("", None, "", True, {})

    def test_a_duplicate_source_account_is_refused_naming_the_id(self, tmp_path):
        db_path = routes_db(tmp_path)
        first = cs.create_import_account(db_path, **import_account())
        with pytest.raises(ValueError, match=f"id {first['id']}") as exc:
            cs.create_import_account(db_path, **import_account(label="again"))
        assert exc.value.field == "source_account"
        # The same string under another source is another account.
        cs.create_import_account(db_path, **import_account(source="monarch-csv"))

    @pytest.mark.parametrize("overrides, field", [
        ({"source": "fidelity-positions-csv"}, "source"),
        ({"source": "nosuch"}, "source"),
        ({"source_account": "  "}, "source_account"),
        ({"source_account": "two\nlines"}, "source_account"),
        ({"label": "a\nb"}, "label"),
        ({"starts_on": "12/01/2026"}, "starts_on"),
        ({"starts_on": "2026-02-30"}, "starts_on"),
        ({"starts_on": 20261201}, "starts_on"),
        ({"monarch_account": "Everyday Card"}, "monarch_account"),
        ({"enabled": "yes"}, "enabled"),
        ({"ledgers": ["Household"]}, "ledgers"),
        ({"ledgers": {"Household": "not an account"}}, "ledgers.household"),
        ({"ledgers": {"": "Assets:Bank"}}, "ledgers"),
        ({"ledgers": {"Household": "Assets:A", "HOUSEHOLD": "Assets:B"}},
         "ledgers.household"),
        ({"nosuch": 1}, None),
    ])
    def test_a_bad_field_is_refused_with_its_path(self, tmp_path, overrides, field):
        db_path = routes_db(tmp_path)
        with pytest.raises(ValueError) as exc:
            cs.create_import_account(db_path, **import_account(**overrides))
        assert getattr(exc.value, "field", None) == field
        assert cs.list_import_accounts(db_path) == []

    def test_two_accounts_cannot_replace_one_monarch_account(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.create_import_account(db_path, **import_account(
            starts_on="2026-12-01", monarch_account="Everyday Card",
        ))
        with pytest.raises(ValueError) as exc:
            cs.create_import_account(db_path, **import_account(
                source_account="Other Card (Example Bank)",
                starts_on="2026-11-01", monarch_account="Everyday Card",
            ))
        assert exc.value.field == "monarch_account"

    def test_an_update_is_validated_whole(self, tmp_path):
        db_path = routes_db(tmp_path)
        created = cs.create_import_account(db_path, **import_account(
            starts_on="2026-12-01", monarch_account="Everyday Card",
        ))
        with pytest.raises(ValueError) as exc:
            cs.update_import_account(db_path, created["id"], starts_on=None)
        assert exc.value.field == "monarch_account"
        with pytest.raises(ValueError):
            cs.update_import_account(db_path, created["id"], nosuch=1)
        assert cs.get_import_account(db_path, created["id"]) == created

    def test_known_ledgers_refuse_a_new_ledger_and_keep_a_stored_one(self, tmp_path):
        db_path = routes_db(tmp_path)
        with pytest.raises(ValueError) as exc:
            cs.create_import_account(
                db_path, **import_account(ledgers={"Elsewhere": "Assets:Bank"}),
                known_ledgers=["Household"],
            )
        assert exc.value.field == "ledgers.elsewhere"
        created = cs.create_import_account(
            db_path, **import_account(ledgers={
                "Household": "Liabilities:Example:Everyday",
                "Studio": "Equity:Owner-Contributions",
            }),
            known_ledgers=["Household", "Studio"],
        )
        updated = cs.update_import_account(
            db_path, created["id"], known_ledgers=["Household"], ledgers={
                "household": "Liabilities:Example:Other",
                "studio": "Equity:Owner-Contributions",
            },
        )
        assert updated["ledgers"]["household"] == "Liabilities:Example:Other"
        with pytest.raises(ValueError):
            cs.update_import_account(
                db_path, created["id"], known_ledgers=["Household"], ledgers={
                    "studio": "Equity:Changed",
                },
            )

    def test_list_filters_by_source(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.create_import_account(db_path, **import_account())
        cs.create_import_account(db_path, **import_account(source="monarch-csv"))
        assert [a["source"] for a in cs.list_import_accounts(
            db_path, source="monarch-csv",
        )] == ["monarch-csv"]

    def test_monarch_cutovers_name_only_enabled_accounts_that_replace_one(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.create_import_account(db_path, **import_account(
            starts_on="2026-12-01", monarch_account="Everyday Card",
        ))
        cs.create_import_account(db_path, **import_account(
            source_account="Joint Checking (Example Bank)",
            starts_on="2026-11-15", monarch_account="Joint Checking", enabled=False,
        ))
        cs.create_import_account(db_path, **import_account(
            source_account="Studio Card (Other Bank)", starts_on="2026-10-01",
        ))
        assert cs.monarch_cutovers(db_path) == {"Everyday Card": "2026-12-01"}


class TestImportAccountEndsOn:
    def test_ends_on_round_trips_and_defaults_to_none(self, tmp_path):
        db_path = routes_db(tmp_path)
        created = cs.create_import_account(db_path, **import_account())
        assert created["ends_on"] is None
        updated = cs.update_import_account(
            db_path, created["id"], starts_on="2026-01-01", ends_on="2026-07-01",
        )
        assert (updated["starts_on"], updated["ends_on"]) == ("2026-01-01", "2026-07-01")
        assert cs.get_import_account(db_path, created["id"]) == updated
        cleared = cs.update_import_account(db_path, created["id"], ends_on=None)
        assert cleared["ends_on"] is None

    def test_an_end_alone_is_allowed(self, tmp_path):
        db_path = routes_db(tmp_path)
        created = cs.create_import_account(db_path, **import_account(ends_on="2026-07-01"))
        assert (created["starts_on"], created["ends_on"]) == (None, "2026-07-01")

    @pytest.mark.parametrize("fields", [
        {"ends_on": "07/01/2026"},
        {"ends_on": "2026-02-30"},
        {"starts_on": "2026-07-01", "ends_on": "2026-07-01"},
        {"starts_on": "2026-07-02", "ends_on": "2026-07-01"},
    ])
    def test_a_bad_or_empty_range_is_refused_on_ends_on(self, tmp_path, fields):
        db_path = routes_db(tmp_path)
        with pytest.raises(ValueError) as exc:
            cs.create_import_account(db_path, **import_account(**fields))
        assert exc.value.field == "ends_on"
        assert cs.list_import_accounts(db_path) == []

    def test_an_update_moving_the_start_past_the_end_is_refused(self, tmp_path):
        db_path = routes_db(tmp_path)
        created = cs.create_import_account(db_path, **import_account(ends_on="2026-07-01"))
        with pytest.raises(ValueError) as exc:
            cs.update_import_account(db_path, created["id"], starts_on="2026-08-01")
        assert exc.value.field == "ends_on"
        assert cs.get_import_account(db_path, created["id"])["starts_on"] is None

    def test_an_older_database_gains_the_column(self, tmp_path):
        db_path = routes_db(tmp_path)
        with sqlite3.connect(db_path) as conn:
            conn.execute("ALTER TABLE import_accounts DROP COLUMN ends_on")
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        with sqlite3.connect(db_path) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(import_accounts)")}
        assert "ends_on" in columns


MONARCH_CARD_ID = "160000000000000101"


class TestImportAccountReplaces:
    def _monarch(self, db_path, **fields):
        return cs.create_import_account(db_path, **import_account(
            source="monarch-api", source_account=MONARCH_CARD_ID, label="Everyday Card",
            **fields,
        ))

    def test_a_new_account_replacing_an_old_one_sets_both_dates_in_one_write(self, tmp_path):
        db_path = routes_db(tmp_path)
        old = self._monarch(db_path)
        new = cs.create_import_account(
            db_path, **import_account(starts_on="2026-06-01"), replaces=old["id"],
        )
        assert new["starts_on"] == "2026-06-01"
        assert cs.get_import_account(db_path, old["id"])["ends_on"] == "2026-06-01"

    def test_an_update_can_replace_too(self, tmp_path):
        db_path = routes_db(tmp_path)
        old = self._monarch(db_path, starts_on="2025-01-01", ends_on="2027-01-01")
        new = cs.create_import_account(db_path, **import_account())
        updated = cs.update_import_account(
            db_path, new["id"], starts_on="2026-06-01", replaces=old["id"],
        )
        assert updated["starts_on"] == "2026-06-01"
        assert cs.get_import_account(db_path, old["id"])["ends_on"] == "2026-06-01"

    @pytest.mark.parametrize("case", ["no_start", "unknown", "starts_later", "not_an_id"])
    def test_a_refusal_writes_neither_side(self, tmp_path, case):
        db_path = routes_db(tmp_path)
        old = self._monarch(db_path, starts_on="2026-01-01")
        fields = import_account(starts_on="2026-06-01")
        replaces: object = old["id"]
        if case == "no_start":
            fields.pop("starts_on")
        elif case == "unknown":
            replaces = old["id"] + 100
        elif case == "starts_later":
            fields["starts_on"] = "2026-01-01"
        else:
            replaces = "one"
        with pytest.raises(ValueError) as exc:
            cs.create_import_account(db_path, **fields, replaces=replaces)
        assert exc.value.field == "replaces"
        assert [a["id"] for a in cs.list_import_accounts(db_path)] == [old["id"]]
        assert cs.get_import_account(db_path, old["id"])["ends_on"] is None

    def test_an_account_cannot_replace_itself(self, tmp_path):
        db_path = routes_db(tmp_path)
        account = cs.create_import_account(db_path, **import_account())
        with pytest.raises(ValueError) as exc:
            cs.update_import_account(
                db_path, account["id"], starts_on="2026-06-01", replaces=account["id"],
            )
        assert exc.value.field == "replaces"
        assert cs.get_import_account(db_path, account["id"])["starts_on"] is None


def account_rules(db_path, source_account=CARD):
    return [
        r for r in cs.list_transaction_rules(db_path, include_disabled=True)
        if any(c["field"] == "account" and c["value"] == source_account
               for c in r["conditions"])
    ]


class TestImportAccountTags:
    def test_tags_write_an_ordinary_rule_and_clearing_deletes_it(self, tmp_path):
        db_path = routes_db(tmp_path)
        account = cs.create_import_account(db_path, **import_account(), tags=["consulting"])
        assert account["tags"] == ["consulting"]
        (rule,) = account_rules(db_path)
        assert rule["source"] == "fidelity-fullview-csv"
        assert rule["origin"] == "user"
        assert rule["name"] == "Everyday card"
        assert rule["conditions"] == [{"field": "account", "op": "exact", "value": CARD}]
        assert rule["actions"] == [{"type": "tags", "add": ["consulting"]}]
        assert "consulting" in {t["name"] for t in cs.list_tags(db_path)}
        assert cs.list_import_accounts(db_path)[0]["tags"] == ["consulting"]

        again = cs.update_import_account(db_path, account["id"], tags=["consulting"])
        assert again["tags"] == ["consulting"]
        assert len(account_rules(db_path)) == 1

        both = cs.update_import_account(db_path, account["id"], tags=["consulting", "travel"])
        assert both["tags"] == ["consulting", "travel"]
        (rule,) = account_rules(db_path)
        assert rule["actions"] == [{"type": "tags", "add": ["consulting", "travel"]}]

        fewer = cs.update_import_account(db_path, account["id"], tags=["travel"])
        assert fewer["tags"] == ["travel"]
        (rule,) = account_rules(db_path)
        assert rule["actions"] == [{"type": "tags", "add": ["travel"]}]

        off = cs.update_import_account(db_path, account["id"], tags=[])
        assert off["tags"] == []
        assert account_rules(db_path) == []

    def test_an_account_without_the_rule_has_no_tags(self, tmp_path):
        db_path = routes_db(tmp_path)
        account = cs.create_import_account(db_path, **import_account())
        assert account["tags"] == []
        # The same account string under another source is another account's rule.
        cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "account", "op": "exact", "value": CARD}],
            actions=[{"type": "tags", "add": ["business"]}],
        )
        assert cs.get_import_account(db_path, account["id"])["tags"] == []

    def test_an_existing_business_rule_reads_back_as_its_tag(self, tmp_path):
        """What the business switch stored before needs no migration."""
        db_path = routes_db(tmp_path)
        account = cs.create_import_account(db_path, **import_account())
        cs.create_transaction_rule(
            db_path, source="fidelity-fullview-csv", name="Everyday card",
            conditions=[{"field": "account", "op": "exact", "value": CARD}],
            actions=[{"type": "tags", "add": ["business"]}],
        )
        assert cs.get_import_account(db_path, account["id"])["tags"] == ["business"]
        cs.update_import_account(db_path, account["id"], tags=[])
        assert account_rules(db_path) == []

    def test_a_disabled_rule_does_not_count(self, tmp_path):
        db_path = routes_db(tmp_path)
        cs.create_transaction_rule(
            db_path, source="fidelity-fullview-csv", enabled=False,
            conditions=[{"field": "account", "op": "exact", "value": CARD}],
            actions=[{"type": "tags", "add": ["travel"]},
                     {"type": "notes", "notes": "Card spend"}],
        )
        account = cs.create_import_account(db_path, **import_account())
        assert account["tags"] == []
        # Saving no tags leaves the disabled rule as it was.
        cs.update_import_account(db_path, account["id"], tags=[])
        (rule,) = account_rules(db_path)
        assert rule["enabled"] is False
        assert {"type": "tags", "add": ["travel"]} in rule["actions"]
        # Enabling it through the account would switch its notes on too.
        with pytest.raises(ValueError) as exc:
            cs.update_import_account(db_path, account["id"], tags=["consulting"])
        assert exc.value.field == "tags"

    def test_a_disabled_rule_holding_only_tags_is_enabled(self, tmp_path):
        db_path = routes_db(tmp_path)
        existing = cs.create_transaction_rule(
            db_path, source="fidelity-fullview-csv", enabled=False,
            conditions=[{"field": "account", "op": "exact", "value": CARD}],
            actions=[{"type": "tags", "add": ["business"]}],
        )
        account = cs.create_import_account(db_path, **import_account())
        on = cs.update_import_account(db_path, account["id"], tags=["business"])
        assert on["tags"] == ["business"]
        (rule,) = account_rules(db_path)
        assert rule["id"] == existing["id"]
        assert rule["enabled"] is True

    def test_a_rule_already_on_the_account_takes_the_tags_and_keeps_its_actions(self, tmp_path):
        db_path = routes_db(tmp_path)
        existing = cs.create_transaction_rule(
            db_path, source="fidelity-fullview-csv", name="Card notes",
            conditions=[{"field": "account", "op": "exact", "value": CARD}],
            actions=[{"type": "notes", "notes": "Card spend"}],
        )
        account = cs.create_import_account(db_path, **import_account())
        on = cs.update_import_account(db_path, account["id"], tags=["consulting"])
        assert on["tags"] == ["consulting"]
        (rule,) = account_rules(db_path)
        assert rule["id"] == existing["id"]
        assert rule["name"] == "Card notes"
        assert rule["actions"] == [
            {"type": "notes", "notes": "Card spend"},
            {"type": "tags", "add": ["consulting"]},
        ]

        cs.update_import_account(db_path, account["id"], tags=[])
        (rule,) = account_rules(db_path)
        assert rule["actions"] == [{"type": "notes", "notes": "Card spend"}]

    def test_swapping_a_tag_edits_the_rule_in_place(self, tmp_path):
        """A rule edited in Rules keeps what it was given when its tag changes."""
        db_path = routes_db(tmp_path)
        account = cs.create_import_account(db_path, **import_account(), tags=["business"])
        (rule,) = account_rules(db_path)
        fields = {key: rule[key] for key in rule_engine.RULE_V2_FIELDS}
        cs.update_transaction_rule(
            db_path, rule["id"],
            **{**fields, "name": "My studio card rule", "priority": 5, "note": "keep me"},
        )
        swapped = cs.update_import_account(db_path, account["id"], tags=["consulting"])
        assert swapped["tags"] == ["consulting"]
        (after,) = account_rules(db_path)
        assert after["id"] == rule["id"]
        assert (after["name"], after["priority"], after["note"]) == (
            "My studio card rule", 5, "keep me",
        )
        assert after["actions"] == [{"type": "tags", "add": ["consulting"]}]

    def test_swapping_beside_a_disabled_rule_edits_the_enabled_one(self, tmp_path):
        db_path = routes_db(tmp_path)
        account = cs.create_import_account(db_path, **import_account(), tags=["business"])
        (enabled,) = account_rules(db_path)
        # A migrated database can hold a second rule on the same key.
        with cs._connect(db_path) as conn:
            cs._insert_rule_v2(conn, rule_engine.validate_rule_v2({
                "name": "Old", "source": "fidelity-fullview-csv", "enabled": False,
                "conditions": [{"field": "account", "op": "exact", "value": CARD}],
                "actions": [{"type": "notes", "notes": "Card spend"}],
            }, category_ids=set()))
        swapped = cs.update_import_account(db_path, account["id"], tags=["consulting"])
        assert swapped["tags"] == ["consulting"]
        by_id = {r["id"]: r for r in account_rules(db_path)}
        assert by_id[enabled["id"]]["actions"] == [{"type": "tags", "add": ["consulting"]}]

    def test_renaming_the_source_account_moves_the_rule(self, tmp_path):
        db_path = routes_db(tmp_path)
        account = cs.create_import_account(
            db_path, **import_account(), tags=["consulting", "travel"],
        )
        renamed = cs.update_import_account(
            db_path, account["id"], source_account="Everyday Card (New Number)",
        )
        assert renamed["tags"] == ["consulting", "travel"]
        assert account_rules(db_path) == []
        (rule,) = account_rules(db_path, "Everyday Card (New Number)")
        assert rule["actions"] == [{"type": "tags", "add": ["consulting", "travel"]}]

    def test_renaming_with_new_tags_moves_the_new_ones(self, tmp_path):
        db_path = routes_db(tmp_path)
        account = cs.create_import_account(db_path, **import_account(), tags=["consulting"])
        moved = cs.update_import_account(
            db_path, account["id"], source_account="Everyday Card (New Number)",
            tags=["travel"],
        )
        assert moved["tags"] == ["travel"]
        assert account_rules(db_path) == []

    def test_deleting_the_account_leaves_the_rule(self, tmp_path):
        db_path = routes_db(tmp_path)
        account = cs.create_import_account(db_path, **import_account(), tags=["consulting"])
        assert cs.delete_import_account(db_path, account["id"]) is True
        assert len(account_rules(db_path)) == 1

    def test_a_refused_account_write_leaves_no_rule(self, tmp_path):
        db_path = routes_db(tmp_path)
        with pytest.raises(ValueError):
            cs.create_import_account(
                db_path, **import_account(starts_on="bad"), tags=["consulting"],
            )
        assert account_rules(db_path) == []

    @pytest.mark.parametrize("tags, field", [
        ("consulting", "tags"),
        ([1], "tags[0]"),
        (["ok", "not ok"], "tags[1]"),
        ([f"t{i}" for i in range(21)], "tags"),
    ])
    def test_tags_must_be_a_list_of_tag_names(self, tmp_path, tags, field):
        db_path = routes_db(tmp_path)
        with pytest.raises(ValueError) as exc:
            cs.create_import_account(db_path, **import_account(), tags=tags)
        assert exc.value.field == field
        assert cs.list_import_accounts(db_path) == []

    def test_names_are_normalized_and_deduped(self, tmp_path):
        db_path = routes_db(tmp_path)
        account = cs.create_import_account(
            db_path, **import_account(), tags=[" Consulting ", "consulting", "Travel"],
        )
        assert account["tags"] == ["consulting", "travel"]

    def test_business_is_no_longer_a_write_option(self, tmp_path):
        assert "business" not in cs.IMPORT_ACCOUNT_WRITE_OPTIONS
        assert "tags" in cs.IMPORT_ACCOUNT_WRITE_OPTIONS
        db_path = routes_db(tmp_path)
        with pytest.raises(ValueError, match="unknown import account field"):
            cs.create_import_account(db_path, **import_account(), business=True)


class TestFidelityCategorySeed:
    def _fidelity_rules(self, db_path):
        return [
            r for r in cs.list_transaction_rules(db_path, origin="seed")
            if r["source"] == cs.FIDELITY_SOURCE
        ]

    def _rule_for(self, db_path, category, subcategory):
        return next(
            r for r in cs.list_transaction_rules(db_path)
            if r["source"] == cs.FIDELITY_SOURCE
            and [c["value"] for c in r["conditions"]] == [category, subcategory]
        )

    def test_the_shipped_file_holds_unique_pairs_of_valid_accounts(self):
        pairs = cs.fidelity_category_pairs()
        assert len(pairs) >= 47
        keys = [(p["category"].lower(), p["subcategory"].lower()) for p in pairs]
        assert len(set(keys)) == len(keys)
        for pair in pairs:
            assert set(pair) == {"category", "subcategory", "monarch", "account"}
            assert pair["category"].strip() and pair["subcategory"].strip()
            assert pair["monarch"].strip() == pair["monarch"] != ""
            assert cs._is_account(pair["account"]), pair["account"]

    def test_one_monarch_name_books_one_account(self):
        """A name the seed knows books its seed account, so the second and
        third tiers agree; any other name means one account wherever it is used."""
        by_name: dict[str, set[str]] = {}
        for pair in cs.fidelity_category_pairs():
            by_name.setdefault(pair["monarch"], set()).add(pair["account"])
        for name, accounts in by_name.items():
            assert len(accounts) == 1, name
            if name in MONARCH_CATEGORY_MAP:
                assert accounts == {MONARCH_CATEGORY_MAP[name]}, name
        assert len(set(by_name) & set(MONARCH_CATEGORY_MAP)) >= 20

    def test_the_v1_pairs_are_kept_for_the_reseed(self):
        v1 = cs.fidelity_v1_pairs()
        assert len(v1) == 90
        assert ("Food & Dining", "Groceries") in v1
        assert all(isinstance(c, str) and isinstance(s, str) for c, s in v1)

    def test_a_fresh_database_seeds_one_category_rule_per_pair(self, tmp_path):
        db_path = routes_db(tmp_path)
        pairs = {
            (p["category"], p["subcategory"]): p for p in cs.fidelity_category_pairs()
        }
        categories = {c["id"]: c for c in cs.list_categories(db_path)}
        rules = self._fidelity_rules(db_path)
        assert len(rules) == len(pairs)
        for rule in rules:
            assert (rule["priority"], rule["origin"]) == (900, "seed")
            category, subcategory = rule["conditions"]
            assert (category["field"], category["op"]) == ("category", "iexact")
            assert (subcategory["field"], subcategory["op"]) == ("subcategory", "iexact")
            (action,) = rule["actions"]
            assert action["type"] == "category"
            assert categories[action["category_id"]]["account"] == (
                pairs[(category["value"], subcategory["value"])]["account"]
            )
        assert cs.get_meta(db_path, cs._FIDELITY_SEED_SENTINEL) is not None
        assert cs.get_meta(db_path, cs._FIDELITY_V1_SEED_SENTINEL) is None

    def _reseed(self, db_path):
        self._forget_the_seed(db_path)
        cs._INITIALISED.clear()
        cs.init_db(db_path)

    def test_tier_one_a_monarch_rule_category_wins(self, tmp_path):
        """After conversion the user's own category answers for the name."""
        db_path = routes_db(tmp_path)
        mine = cs.create_category(
            db_path, name="Tools", group_name="Studio", kind="expense",
            account="Expenses:Studio:Tools",
        )
        cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "category", "op": "iexact", "value": "postage & shipping"}],
            actions=[{"type": "category", "category_id": mine["id"]}],
        )
        self._reseed(db_path)
        rule = self._rule_for(db_path, "Business & services", "Shipping & handling")
        assert rule["actions"] == [{"type": "category", "category_id": mine["id"]}]
        assert rule["origin"] == "seed"

    def test_tier_one_ignores_a_book_rule_and_a_disabled_rule(self, tmp_path):
        """A `book` rule is the unconverted shape, and a disabled rule is not
        the user's live mapping; both leave the name to the later tiers."""
        db_path = routes_db(tmp_path)
        mine = cs.create_category(
            db_path, name="Tools", group_name="Studio", kind="expense",
            account="Expenses:Studio:Tools",
        )
        cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "category", "op": "iexact", "value": "Postage & Shipping"}],
            actions=[{"type": "book", "ledger": "studio", "slot": "posting",
                      "account": "Expenses:Studio:Tools"}],
        )
        cs.create_transaction_rule(
            db_path, source="monarch-api", enabled=False,
            conditions=[{"field": "category", "op": "iexact", "value": "Groceries"}],
            actions=[{"type": "category", "category_id": mine["id"]}],
        )
        self._reseed(db_path)
        shipping = self._rule_for(db_path, "Business & services", "Shipping & handling")
        (action,) = shipping["actions"]
        category = cs.get_category(db_path, action["category_id"])
        assert category["account"] == "Expenses:Business:Shipping"
        groceries = self._rule_for(db_path, "Food", "Groceries")
        assert groceries["actions"][0]["category_id"] != mine["id"]

    def test_tier_two_the_seed_category_for_the_name(self, tmp_path):
        """The seed rule's category answers by name, even once its account moved."""
        db_path = routes_db(tmp_path)
        monarch_groceries = next(
            r for r in cs.list_transaction_rules(db_path, origin="seed")
            if r["source"] == "" and r["conditions"][0]["value"] == "Groceries"
        )
        (action,) = monarch_groceries["actions"]
        cs.update_category(db_path, action["category_id"], account="Expenses:Food:Market")
        self._reseed(db_path)
        fidelity = self._rule_for(db_path, "Food", "Groceries")
        assert fidelity["actions"] == [action]

    def test_tier_three_the_pair_account(self, tmp_path):
        """A name no rule answers for books through the category for its account."""
        db_path = routes_db(tmp_path)
        rule = self._rule_for(db_path, "Business & services", "Shipping & handling")
        (action,) = rule["actions"]
        category = cs.get_category(db_path, action["category_id"])
        assert (category["account"], category["origin"]) == ("Expenses:Business:Shipping", "seed")
        # Two names booking one account share the category.
        cash = {
            self._rule_for(db_path, "Cash & ATM", sub)["actions"][0]["category_id"]
            for sub in ("Online payment service", "Checks & ATM")
        }
        assert len(cash) == 1

    def _as_v1_database(self, db_path, *, at="2026-11-01T00:00:00+00:00"):
        """Replace the v2 seed with what the v1 seeder left: its pairs as
        untouched seed rules and its sentinel, no v2 sentinel."""
        self._forget_the_seed(db_path)
        category_id = cs.list_categories(db_path)[0]["id"]
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            for category, subcategory in cs.fidelity_v1_pairs():
                cs._insert_rule_v2(conn, {
                    "name": "", "source": cs.FIDELITY_SOURCE, "priority": 900,
                    "enabled": True, "origin": "seed", "note": "",
                    "conditions": [
                        {"field": "category", "op": "iexact", "value": category},
                        {"field": "subcategory", "op": "iexact", "value": subcategory},
                    ],
                    "actions": [{"type": "category", "category_id": category_id}],
                }, created_at=at)
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES (?, ?)",
                (cs._FIDELITY_V1_SEED_SENTINEL, at),
            )
            conn.commit()

    def test_v2_replaces_an_untouched_v1_seed(self, tmp_path):
        db_path = routes_db(tmp_path)
        self._as_v1_database(db_path)
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        rules = self._fidelity_rules(db_path)
        keys = {tuple(c["value"] for c in r["conditions"]) for r in rules}
        assert keys == {
            (p["category"], p["subcategory"]) for p in cs.fidelity_category_pairs()
        }
        assert cs.get_meta(db_path, cs._FIDELITY_SEED_SENTINEL) is not None
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        assert len(self._fidelity_rules(db_path)) == len(keys)

    def test_the_reseed_keeps_an_edited_v1_rule_and_skips_a_deleted_pair(self, tmp_path):
        db_path = routes_db(tmp_path)
        self._as_v1_database(db_path)
        v1 = {tuple(c["value"] for c in r["conditions"]): r for r in self._fidelity_rules(db_path)}
        # Both pairs are spelled the same way in v1 and v2.
        edited = v1[("Home", "Mortgage & Rent")]
        deleted = v1[("Pets", "Veterinary")]
        cs.update_transaction_rule(
            db_path, edited["id"], source=cs.FIDELITY_SOURCE,
            conditions=edited["conditions"],
            actions=[{"type": "tags", "add": ["household"]}],
        )
        assert cs.delete_transaction_rule(db_path, deleted["id"]) is True
        cs._INITIALISED.clear()
        cs.init_db(db_path)

        kept = cs.get_transaction_rule(db_path, edited["id"])
        assert kept["actions"] == [{"type": "tags", "add": ["household"]}]
        fidelity = [
            r for r in cs.list_transaction_rules(db_path)
            if r["source"] == cs.FIDELITY_SOURCE
        ]
        keys = [tuple(c["value"] for c in r["conditions"]) for r in fidelity]
        assert keys.count(("Home", "Mortgage & Rent")) == 1
        assert ("Pets", "Veterinary") not in keys
        # Every other untouched v1 rule is gone; every other v2 pair is there.
        v1_ids = {r["id"] for r in v1.values()}
        assert {r["id"] for r in fidelity} & v1_ids == {edited["id"]}
        expected = {
            (p["category"], p["subcategory"]) for p in cs.fidelity_category_pairs()
        } - {("Pets", "Veterinary")}
        assert set(keys) == expected

    def test_an_edited_v1_rule_spelled_in_another_case_still_covers_its_pair(self, tmp_path):
        """v1 wrote `Electronics & Software`, the export spells `software`;
        both match the same rows, so v2 adds no second rule beside the kept one."""
        db_path = routes_db(tmp_path)
        self._as_v1_database(db_path)
        edited = next(
            r for r in self._fidelity_rules(db_path)
            if [c["value"] for c in r["conditions"]] == ["Shopping", "Electronics & Software"]
        )
        cs.update_transaction_rule(
            db_path, edited["id"], source=cs.FIDELITY_SOURCE,
            conditions=edited["conditions"],
            actions=[{"type": "tags", "add": ["household"]}],
        )
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        matching = [
            r for r in cs.list_transaction_rules(db_path)
            if r["source"] == cs.FIDELITY_SOURCE
            and [c["value"].lower() for c in r["conditions"]]
            == ["shopping", "electronics & software"]
        ]
        assert [r["id"] for r in matching] == [edited["id"]]

    def test_the_seed_reuses_the_monarch_seeds_categories(self, tmp_path):
        db_path = routes_db(tmp_path)
        accounts = [c["account"] for c in cs.list_categories(db_path)]
        assert len(accounts) == len(set(accounts))
        monarch_groceries = next(
            r for r in cs.list_transaction_rules(db_path, origin="seed")
            if r["source"] == "" and r["conditions"][0]["value"] == "Groceries"
        )
        fidelity_groceries = next(
            r for r in self._fidelity_rules(db_path)
            if r["conditions"][1]["value"] == "Groceries"
        )
        assert fidelity_groceries["actions"] == monarch_groceries["actions"]

    def test_a_seeded_rule_classifies_a_fidelity_row(self, tmp_path):
        db_path = routes_db(tmp_path)
        stored = cs.load_rules_for_run(db_path, cs.FIDELITY_SOURCE)
        compiled, dropped = rule_engine.compile_rules_v2_reporting(stored)
        assert dropped == []
        txn = NormalizedTransaction(
            date=date(2026, 12, 10), amount=Decimal("-12.34"),
            payee="Corner Bakery Example", description="Corner Bakery Example",
            category="FOOD", subcategory="groceries", txn_type="expense",
            account_name=CARD,
        )
        cls = rule_engine.classify(
            txn, rule_engine.rules_v2_in_scope(compiled, cs.FIDELITY_SOURCE),
        )
        groceries = next(
            c for c in cs.list_categories(db_path)
            if c["account"] == "Expenses:Food:Groceries"
        )
        assert cls.category_id == groceries["id"]
        # The seed is scoped to its source: a Monarch row is untouched by it.
        monarch = cs.load_rules_for_run(db_path, "monarch-api")
        assert all(r.source != cs.FIDELITY_SOURCE for r in monarch)

    def test_a_deleted_seed_rule_stays_deleted(self, tmp_path):
        db_path = routes_db(tmp_path)
        victim = self._fidelity_rules(db_path)[0]
        assert cs.delete_transaction_rule(db_path, victim["id"]) is True
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        assert victim["id"] not in [r["id"] for r in self._fidelity_rules(db_path)]

    def _forget_the_seed(self, db_path):
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "DELETE FROM transaction_rules_v2 WHERE source = ?", (cs.FIDELITY_SOURCE,),
            )
            conn.execute(
                "DELETE FROM schema_meta WHERE key = ?", (cs._FIDELITY_SEED_SENTINEL,),
            )
            conn.commit()

    def test_an_existing_database_is_seeded_once_on_upgrade(self, tmp_path):
        """A database from before this seed has the Monarch seed and no sentinel."""
        db_path = routes_db(tmp_path)
        self._forget_the_seed(db_path)
        before = len(cs.list_categories(db_path))
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        assert len(self._fidelity_rules(db_path)) == len(cs.fidelity_category_pairs())
        assert len(cs.list_categories(db_path)) == before
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        assert len(self._fidelity_rules(db_path)) == len(cs.fidelity_category_pairs())

    def test_a_pair_a_user_rule_already_covers_is_left_to_that_rule(self, tmp_path):
        db_path = routes_db(tmp_path)
        self._forget_the_seed(db_path)
        mine = cs.create_transaction_rule(
            db_path, source=cs.FIDELITY_SOURCE,
            conditions=[
                {"field": "category", "op": "iexact", "value": "Food"},
                {"field": "subcategory", "op": "iexact", "value": "Groceries"},
            ],
            actions=[{"type": "tags", "add": ["household"]}],
        )
        cs._INITIALISED.clear()
        cs.init_db(db_path)
        assert len(self._fidelity_rules(db_path)) == len(cs.fidelity_category_pairs()) - 1
        assert cs.get_transaction_rule(db_path, mine["id"]) == mine

    def test_a_failed_seed_leaves_nothing_and_retries(self, tmp_path, monkeypatch):
        db_path = tmp_path / "money.db"

        def broken():
            raise RuntimeError("unreadable")

        monkeypatch.setattr(cs, "fidelity_category_pairs", broken)
        cs.init_db(db_path)
        assert self._fidelity_rules(db_path) == []
        assert cs.get_meta(db_path, cs._FIDELITY_SEED_SENTINEL) is None
        monkeypatch.undo()
        cs.init_db(db_path)
        assert len(self._fidelity_rules(db_path)) == len(cs.fidelity_category_pairs())


# =============================================================================
# The Monarch category conversion
# =============================================================================


def monarch_book_rule(db_path, name, account, *, ledger="studio", **fields):
    """A migrated Monarch map rule: `category iexact <name>` books `ledger`'s posting."""
    return cs.create_transaction_rule(
        db_path, source="monarch-api", origin="migrated",
        conditions=[{"field": "category", "op": "iexact", "value": name}],
        actions=[{"type": "book", "ledger": ledger, "slot": "posting", "account": account}],
        **fields,
    )


def conversion_db(tmp_path):
    db_path = routes_db(tmp_path)
    cs.upsert_monarch_profile(db_path, "studio", ledger="studio")
    return db_path


def seed_category_for(db_path, monarch_name):
    rule = next(
        r for r in cs.list_transaction_rules(db_path, origin="seed")
        if r["source"] == "" and r["conditions"][0]["value"] == monarch_name
    )
    return rule["actions"][0]["category_id"]


def entry_named(proposal, name):
    return next(e for e in proposal["entries"] if name in e["monarch_names"])


def monarch_posting(db_path, category, *, ledger="studio", payee="Example Payee"):
    """The posting a legacy Monarch sync would book for one row, through the
    same loader and booker it uses."""
    from istota.money.core.transactions import _classify_and_book, load_import_rules

    loaded, dropped = load_import_rules(db_path, ledger, "monarch-api")
    assert dropped == []
    txn = NormalizedTransaction(
        date=date(2026, 12, 1), amount=-10.0, payee=payee, category=category,
    )
    return _classify_and_book(
        txn, loaded.rules, loaded.categories, ledger, "Assets:Example:Checking",
    ).posting


def track_synced(db_path, rows, *, profile="studio"):
    from istota.money import db as money_db

    money_db.init_db(db_path)
    with money_db.get_db(db_path) as conn:
        money_db.track_monarch_transactions_batch(conn, [
            {"txn_date": "2026-11-01", "amount": -10.0, "src_source": "monarch-api",
             **row}
            for row in rows
        ], profile=profile)


class TestMonarchCategoryConversionProposal:
    def test_names_differing_only_in_spelling_collapse_when_accounts_agree(self, tmp_path):
        db_path = conversion_db(tmp_path)
        monarch_book_rule(db_path, "Postage & Delivery", "Expenses:Postage")
        monarch_book_rule(db_path, "Postage and Delivery", "Expenses:Postage")
        monarch_book_rule(db_path, "Gifts & Donations", "Expenses:Gifts")
        monarch_book_rule(db_path, "Gifts and Donations", "Expenses:Donations")
        proposal = cs.convert_monarch_category_rules(db_path)
        postage = entry_named(proposal, "Postage & Delivery")
        assert sorted(postage["monarch_names"]) == ["Postage & Delivery", "Postage and Delivery"]
        assert len(postage["rule_ids"]) == 2
        assert entry_named(proposal, "Gifts and Donations")["monarch_names"] == [
            "Gifts and Donations",
        ]
        assert entry_named(proposal, "Gifts & Donations")["monarch_names"] == [
            "Gifts & Donations",
        ]

    def test_a_seed_name_resolves_to_its_seed_category_and_keeps_its_default(self, tmp_path):
        db_path = conversion_db(tmp_path)
        rule = monarch_book_rule(db_path, "Groceries", "Expenses:Personal-Expense")
        proposal = cs.convert_monarch_category_rules(db_path)
        entry = entry_named(proposal, "Groceries")
        assert entry["category"]["id"] == seed_category_for(db_path, "Groceries")
        assert entry["account"] == "Expenses:Food:Groceries"
        assert entry["ledger_accounts"] == {"studio": "Expenses:Personal-Expense"}
        assert entry["rule_ids"] == [{"id": rule["id"], "updated_at": rule["updated_at"]}]

    def test_a_second_name_on_one_seed_category_with_other_accounts_gets_a_new_one(
        self, tmp_path,
    ):
        db_path = conversion_db(tmp_path)
        monarch_book_rule(db_path, "Income", "Income:Consulting")
        monarch_book_rule(db_path, "Paycheck", "Income:Wages")
        proposal = cs.convert_monarch_category_rules(db_path)
        salary = seed_category_for(db_path, "Income")
        assert entry_named(proposal, "Income")["category"]["id"] == salary
        paycheck = entry_named(proposal, "Paycheck")
        assert paycheck["category"]["id"] is None
        assert (paycheck["category"]["name"], paycheck["category"]["kind"]) == (
            "Paycheck", "income",
        )
        # Suggested from the category, never copied from the studio account.
        assert paycheck["account"] == "Income:Paycheck"
        assert paycheck["ledger_accounts"] == {"studio": "Income:Wages"}

    def test_a_new_category_takes_its_kind_from_the_account_root(self, tmp_path):
        db_path = conversion_db(tmp_path)
        monarch_book_rule(db_path, "Owner Draw", "Equity:Owner-Draws")
        monarch_book_rule(db_path, "Studio Rent", "Expenses:Rent")
        proposal = cs.convert_monarch_category_rules(db_path)
        draw = entry_named(proposal, "Owner Draw")
        assert draw["category"]["kind"] == "transfer"
        assert cs._is_account(draw["account"])
        assert draw["account"] != "Equity:Owner-Draws"
        rent = entry_named(proposal, "Studio Rent")
        assert (rent["category"]["kind"], rent["account"]) == ("expense", "Expenses:StudioRent")

    def test_an_existing_category_of_the_same_name_is_reused(self, tmp_path):
        """A `Software` category already booking the same account is taken
        rather than made a second time."""
        db_path = conversion_db(tmp_path)
        existing = cs.create_category(
            db_path, name="Software", kind="expense", account="Expenses:Software",
        )
        monarch_book_rule(db_path, "Software", "Expenses:Software")
        proposal = cs.convert_monarch_category_rules(db_path)
        assert entry_named(proposal, "Software")["category"]["id"] == existing["id"]

    def test_a_seed_category_another_rule_books_through_is_not_moved(self, tmp_path):
        """Pointing the studio account at Groceries would move what the user's
        own rule books there, so the proposal makes a new category."""
        db_path = conversion_db(tmp_path)
        cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "payee", "op": "contains", "value": "Market"}],
            actions=[{"type": "category",
                      "category_id": seed_category_for(db_path, "Groceries")}],
        )
        monarch_book_rule(db_path, "Groceries", "Expenses:Personal-Expense")
        entry = entry_named(cs.convert_monarch_category_rules(db_path), "Groceries")
        assert entry["category"]["id"] is None
        assert entry["category"]["name"] == "Groceries"

    def test_rules_it_cannot_convert_are_listed_with_the_reason(self, tmp_path):
        db_path = conversion_db(tmp_path)
        disabled = monarch_book_rule(db_path, "Hobbies", "Expenses:Hobbies", enabled=False)
        two = cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "category", "op": "iexact", "value": "Travel"},
                        {"field": "payee", "op": "contains", "value": "Air"}],
            actions=[{"type": "book", "ledger": "studio", "slot": "posting",
                      "account": "Expenses:Travel"}],
        )
        tagged = cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "category", "op": "iexact", "value": "Meals"}],
            actions=[{"type": "book", "ledger": "studio", "slot": "posting",
                      "account": "Expenses:Meals"},
                     {"type": "tags", "add": ["business"]}],
        )
        ledgerless = cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "category", "op": "iexact", "value": "Fees"}],
            actions=[{"type": "book", "slot": "posting", "account": "Expenses:Fees"}],
        )
        contra = cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "account", "op": "iexact", "value": "Checking"}],
            actions=[{"type": "book", "ledger": "studio", "slot": "contra",
                      "account": "Assets:Checking"}],
        )
        proposal = cs.convert_monarch_category_rules(db_path)
        assert proposal["entries"] == []
        reasons = {row["id"]: row["reason"] for row in proposal["not_converted"]}
        assert reasons == {
            disabled["id"]: "disabled",
            two["id"]: "conditions",
            tagged["id"]: "actions",
            ledgerless["id"]: "no_ledger",
        }
        assert contra["id"] not in reasons


def apply_proposal(db_path, plan=None):
    if plan is None:
        plan = cs.convert_monarch_category_rules(db_path)
    return cs.convert_monarch_category_rules(db_path, plan=plan, apply=True)


class TestMonarchCategoryConversionApply:
    def test_apply_rewrites_the_rules_in_place_and_books_as_before(self, tmp_path):
        db_path = conversion_db(tmp_path)
        groceries = monarch_book_rule(db_path, "Groceries", "Expenses:Personal-Expense")
        studio_rent = monarch_book_rule(db_path, "Studio Rent", "Expenses:Rent")
        before = {
            name: monarch_posting(db_path, name)
            for name in ("Groceries", "Studio Rent", "Coffee Shops")
        }
        result = apply_proposal(db_path)
        assert result["converted"] == 2
        assert cs.get_meta(db_path, cs._CONVERSION_SENTINEL) is not None

        rewritten = cs.get_transaction_rule(db_path, groceries["id"])
        assert rewritten["conditions"] == groceries["conditions"]
        assert rewritten["priority"] == groceries["priority"]
        assert rewritten["source"] == "monarch-api"
        assert rewritten["actions"] == [
            {"type": "category", "category_id": seed_category_for(db_path, "Groceries")},
        ]
        rent_id = cs.get_transaction_rule(db_path, studio_rent["id"])["actions"][0]["category_id"]
        rent = cs.get_category(db_path, rent_id)
        assert (rent["name"], rent["account"], rent["ledger_accounts"]) == (
            "Studio Rent", "Expenses:StudioRent", {"studio": "Expenses:Rent"},
        )
        assert {name: monarch_posting(db_path, name) for name in before} == before

        backup = json.loads(cs.get_meta(db_path, cs._CONVERSION_BACKUP))
        assert backup[str(groceries["id"])]["actions"] == groceries["actions"]

    def test_an_edited_default_account_is_written(self, tmp_path):
        db_path = conversion_db(tmp_path)
        monarch_book_rule(db_path, "Studio Rent", "Expenses:Rent")
        plan = cs.convert_monarch_category_rules(db_path)
        entry_named(plan, "Studio Rent")["account"] = "Expenses:Home:Rent"
        entry_named(plan, "Studio Rent")["category"]["group_name"] = "Home"
        apply_proposal(db_path, plan)
        rent = next(c for c in cs.list_categories(db_path) if c["name"] == "Studio Rent")
        assert (rent["group_name"], rent["account"]) == ("Home", "Expenses:Home:Rent")
        assert monarch_posting(db_path, "Studio Rent") == "Expenses:Rent"

    def test_a_rule_edited_after_the_proposal_refuses_and_writes_nothing(self, tmp_path):
        db_path = conversion_db(tmp_path)
        rule = monarch_book_rule(db_path, "Studio Rent", "Expenses:Rent")
        plan = cs.convert_monarch_category_rules(db_path)
        cs.update_transaction_rule(
            db_path, rule["id"], source="monarch-api", origin="migrated",
            priority=120, conditions=rule["conditions"], actions=rule["actions"],
        )
        categories = len(cs.list_categories(db_path))
        with pytest.raises(cs.ConversionConflict) as exc:
            apply_proposal(db_path, plan)
        assert exc.value.rule_id == rule["id"]
        assert str(rule["id"]) in str(exc.value)
        assert cs.get_transaction_rule(db_path, rule["id"])["actions"] == rule["actions"]
        assert cs.get_meta(db_path, cs._CONVERSION_SENTINEL) is None
        assert len(cs.list_categories(db_path)) == categories

    def test_revert_restores_the_rules_and_keeps_the_categories(self, tmp_path):
        db_path = conversion_db(tmp_path)
        rule = monarch_book_rule(db_path, "Studio Rent", "Expenses:Rent")
        apply_proposal(db_path)
        categories = len(cs.list_categories(db_path))
        result = cs.revert_monarch_category_conversion(db_path)
        assert result["restored"] == 1
        assert cs.get_transaction_rule(db_path, rule["id"])["actions"] == rule["actions"]
        assert cs.get_meta(db_path, cs._CONVERSION_SENTINEL) is None
        assert cs.get_meta(db_path, cs._CONVERSION_BACKUP) is None
        assert len(cs.list_categories(db_path)) == categories
        with pytest.raises(ValueError):
            cs.revert_monarch_category_conversion(db_path)

    def test_revert_puts_an_existing_categorys_accounts_back(self, tmp_path):
        db_path = conversion_db(tmp_path)
        monarch_book_rule(db_path, "Groceries", "Expenses:Personal-Expense")
        groceries_id = seed_category_for(db_path, "Groceries")
        before = cs.get_category(db_path, groceries_id)
        plan = cs.convert_monarch_category_rules(db_path)
        entry_named(plan, "Groceries")["account"] = "Expenses:Food:Market"
        apply_proposal(db_path, plan)
        converted = cs.get_category(db_path, groceries_id)
        assert converted["account"] == "Expenses:Food:Market"
        assert converted["ledger_accounts"]["studio"] == "Expenses:Personal-Expense"
        cs.revert_monarch_category_conversion(db_path)
        after = cs.get_category(db_path, groceries_id)
        assert (after["account"], after["ledger_accounts"]) == (
            before["account"], before["ledger_accounts"],
        )

    def test_revert_keeps_a_category_edited_since_the_conversion(self, tmp_path):
        db_path = conversion_db(tmp_path)
        monarch_book_rule(db_path, "Groceries", "Expenses:Personal-Expense")
        groceries_id = seed_category_for(db_path, "Groceries")
        apply_proposal(db_path)
        cs.update_category(db_path, groceries_id, account="Expenses:Food:Edited")
        result = cs.revert_monarch_category_conversion(db_path)
        assert result["categories_kept"] == [groceries_id]
        assert cs.get_category(db_path, groceries_id)["account"] == "Expenses:Food:Edited"

    def test_revert_refuses_a_rule_edited_since_the_conversion(self, tmp_path):
        db_path = conversion_db(tmp_path)
        rule = monarch_book_rule(db_path, "Studio Rent", "Expenses:Rent")
        other = monarch_book_rule(db_path, "Studio Supplies", "Expenses:Supplies")
        apply_proposal(db_path)
        converted = cs.get_transaction_rule(db_path, rule["id"])
        cs.update_transaction_rule(
            db_path, rule["id"], source="monarch-api", origin="migrated",
            priority=150, conditions=converted["conditions"],
            actions=converted["actions"],
        )
        with pytest.raises(cs.ConversionConflict) as exc:
            cs.revert_monarch_category_conversion(db_path)
        assert exc.value.rule_id == rule["id"]
        assert cs.get_meta(db_path, cs._CONVERSION_SENTINEL) is not None
        assert cs.get_transaction_rule(db_path, other["id"])["actions"][0]["type"] == "category"

    def test_a_second_conversion_keeps_the_first_ones_backup(self, tmp_path):
        db_path = conversion_db(tmp_path)
        first = monarch_book_rule(db_path, "Studio Rent", "Expenses:Rent")
        apply_proposal(db_path)
        second = monarch_book_rule(db_path, "Studio Supplies", "Expenses:Supplies")
        apply_proposal(db_path)
        cs.revert_monarch_category_conversion(db_path)
        assert cs.get_transaction_rule(db_path, first["id"])["actions"] == first["actions"]
        assert cs.get_transaction_rule(db_path, second["id"])["actions"] == second["actions"]

    def test_the_plan_is_validated_before_anything_is_checked(self, tmp_path):
        db_path = conversion_db(tmp_path)
        monarch_book_rule(db_path, "Studio Rent", "Expenses:Rent")
        plan = cs.convert_monarch_category_rules(db_path)
        plan["entries"][0]["account"] = "not an account"
        with pytest.raises(ValueError) as exc:
            apply_proposal(db_path, plan)
        assert getattr(exc.value, "field", "").startswith("entries[0]")
        assert cs.get_meta(db_path, cs._CONVERSION_SENTINEL) is None


class TestMonarchCategoryConversionChecks:
    def test_a_check_without_apply_passes_and_writes_nothing(self, tmp_path):
        db_path = conversion_db(tmp_path)
        rule = monarch_book_rule(db_path, "Groceries", "Expenses:Personal-Expense")
        track_synced(db_path, [{"id": "t1", "src_category": "Groceries",
                                "src_payee": "Example Market"}])
        plan = cs.convert_monarch_category_rules(db_path)
        result = cs.convert_monarch_category_rules(db_path, plan=plan)
        assert result["checked"] is True
        assert result["rows_checked"] == 1
        assert cs.get_transaction_rule(db_path, rule["id"])["actions"] == rule["actions"]
        assert cs.get_meta(db_path, cs._CONVERSION_SENTINEL) is None

    def test_a_merge_whose_accounts_disagree_is_refused(self, tmp_path):
        db_path = conversion_db(tmp_path)
        monarch_book_rule(db_path, "Gifts & Donations", "Expenses:Gifts")
        monarch_book_rule(db_path, "Gifts and Donations", "Expenses:Donations")
        plan = cs.convert_monarch_category_rules(db_path)
        keep, drop = plan["entries"]
        keep["monarch_names"] += drop["monarch_names"]
        keep["rule_ids"] += drop["rule_ids"]
        plan["entries"] = [keep]
        with pytest.raises(cs.ConversionRefused) as exc:
            apply_proposal(db_path, plan)
        assert exc.value.cases
        assert cs.get_meta(db_path, cs._CONVERSION_SENTINEL) is None

    def test_a_ledger_the_rule_never_booked_gains_the_category_account(self, tmp_path):
        """A second profile on another ledger fell back to an uncategorized
        account for a name the rule booked only in studio. Giving that ledger
        the category's account is what the conversion is for, not a change to
        refuse; studio still books as before."""
        db_path = conversion_db(tmp_path)
        cs.upsert_monarch_profile(db_path, "home", ledger="home")
        monarch_book_rule(db_path, "Advertising & Promotion", "Expenses:Marketing")
        track_synced(db_path, [
            {"id": "t1", "src_category": "Advertising & Promotion"},
        ], profile="home")
        track_synced(db_path, [
            {"id": "t2", "src_category": "Advertising & Promotion"},
        ])
        assert monarch_posting(db_path, "Advertising & Promotion", ledger="home") == (
            "Expenses:Uncategorized:AdvertisingPromotion"
        )
        result = apply_proposal(db_path)
        assert result["converted"] == 1
        assert monarch_posting(db_path, "Advertising & Promotion") == "Expenses:Marketing"
        assert monarch_posting(db_path, "Advertising & Promotion", ledger="home") == (
            "Expenses:AdvertisingPromotion"
        )

    def test_an_earlier_rule_filling_the_category_is_refused(self, tmp_path):
        db_path = conversion_db(tmp_path)
        tools = cs.create_category(
            db_path, name="Tools", kind="expense", account="Expenses:Tools",
        )
        cs.create_transaction_rule(
            db_path, source="monarch-api", priority=10,
            conditions=[{"field": "category", "op": "exact", "value": "Software"}],
            actions=[{"type": "category", "category_id": tools["id"]}],
        )
        monarch_book_rule(db_path, "Software", "Expenses:Software")
        with pytest.raises(cs.ConversionRefused) as exc:
            apply_proposal(db_path)
        assert "Software" in str(exc.value)
        assert cs.get_meta(db_path, cs._CONVERSION_SENTINEL) is None

    def test_a_category_another_rule_books_through_is_refused(self, tmp_path):
        db_path = conversion_db(tmp_path)
        groceries = seed_category_for(db_path, "Groceries")
        cs.create_transaction_rule(
            db_path, source="monarch-api",
            conditions=[{"field": "payee", "op": "contains", "value": "Market"}],
            actions=[{"type": "category", "category_id": groceries}],
        )
        monarch_book_rule(db_path, "Groceries", "Expenses:Personal-Expense")
        plan = cs.convert_monarch_category_rules(db_path)
        entry_named(plan, "Groceries")["category"] = {"id": groceries}
        with pytest.raises(cs.ConversionRefused):
            apply_proposal(db_path, plan)

    def test_a_seed_rule_through_a_category_does_not_hold_it(self, tmp_path):
        """A shipped seed rule names a default the conversion exists to set, so
        mapping a Monarch name onto its seed category is allowed."""
        db_path = conversion_db(tmp_path)
        restaurants = seed_category_for(db_path, "Restaurants")
        monarch_book_rule(db_path, "Restaurants & Cafes", "Expenses:Meals")
        plan = cs.convert_monarch_category_rules(db_path)
        entry = entry_named(plan, "Restaurants & Cafes")
        entry["category"] = {"id": restaurants}
        entry["account"] = "Expenses:Food:Restaurants"
        apply_proposal(db_path, plan)
        assert cs.get_category(db_path, restaurants)["ledger_accounts"] == {
            "studio": "Expenses:Meals",
        }

    def test_a_synced_row_a_seed_rule_books_still_holds_the_category(self, tmp_path):
        """With the seed rule left out of the structure, a real Monarch row it
        classifies is what refuses the move."""
        db_path = conversion_db(tmp_path)
        restaurants = seed_category_for(db_path, "Restaurants")
        monarch_book_rule(db_path, "Restaurants & Cafes", "Expenses:Meals")
        track_synced(db_path, [
            {"id": "t1", "src_category": "Restaurants", "amount": -12.50},
        ])
        plan = cs.convert_monarch_category_rules(db_path)
        entry_named(plan, "Restaurants & Cafes")["category"] = {"id": restaurants}
        with pytest.raises(cs.ConversionRefused):
            apply_proposal(db_path, plan)

    def test_the_row_check_catches_what_the_structure_cannot_see(self, tmp_path):
        """An earlier payee rule only fires on real rows: the synced row shows
        the studio account would move, and the refusal names the category and
        both accounts, never the payee or the amount."""
        db_path = conversion_db(tmp_path)
        tools = cs.create_category(
            db_path, name="Tools", kind="expense", account="Expenses:Tools",
        )
        cs.create_transaction_rule(
            db_path, source="monarch-api", priority=10,
            conditions=[{"field": "payee", "op": "contains", "value": "Acme"}],
            actions=[{"type": "category", "category_id": tools["id"]}],
        )
        monarch_book_rule(db_path, "Software", "Expenses:Software")
        track_synced(db_path, [
            {"id": "t1", "src_category": "Software", "src_payee": "ACME CLOUD EXAMPLE",
             "amount": -29.99},
        ])
        plan = cs.convert_monarch_category_rules(db_path)
        with pytest.raises(cs.ConversionRefused) as exc:
            apply_proposal(db_path, plan)
        message = str(exc.value)
        assert "Software" in message
        assert "Expenses:Software" in message and "Expenses:Tools" in message
        assert "ACME" not in message and "29.99" not in message
        (case,) = exc.value.cases
        assert case["ledger"] == "studio" and case["rows"] == 1
        assert cs.get_meta(db_path, cs._CONVERSION_SENTINEL) is None


class TestCategoryMapWritesAfterConversion:
    def _converted(self, tmp_path):
        db_path = conversion_db(tmp_path)
        monarch_book_rule(db_path, "Studio Rent", "Expenses:Rent")
        apply_proposal(db_path)
        return db_path

    def test_every_category_map_writer_refuses(self, tmp_path):
        db_path = self._converted(tmp_path)
        with pytest.raises(cs.CategoryMapConvertedError):
            cs.set_category_map_entry(db_path, "studio", "Hobbies", "Expenses:Hobbies")
        with pytest.raises(cs.CategoryMapConvertedError):
            cs.unset_category_map_entry(db_path, "studio", "Hobbies")
        with pytest.raises(cs.CategoryMapConvertedError):
            cs.replace_category_map(db_path, "studio", {"Hobbies": "Expenses:Hobbies"})
        assert cs.get_category_map(db_path, "studio") == {}
        assert "Categories" in str(cs.CategoryMapConvertedError())

    def test_a_writer_works_before_the_conversion(self, tmp_path):
        db_path = conversion_db(tmp_path)
        assert cs.set_category_map_entry(
            db_path, "studio", "Hobbies", "Expenses:Hobbies",
        ) == "created"

    def test_a_config_import_naming_a_converted_name_refuses(self, tmp_path):
        db_path = self._converted(tmp_path)
        cfg = cs.load_monarch(db_path)
        cfg.profiles[0].categories = {"studio rent": "Expenses:Rent"}
        with pytest.raises(cs.CategoryMapConvertedError):
            cs.save_monarch(db_path, cfg, replace_collections=False)
        assert cs.get_category_map(db_path, "studio") == {}

    def test_a_config_import_of_other_names_still_saves(self, tmp_path):
        db_path = self._converted(tmp_path)
        cfg = cs.load_monarch(db_path)
        cfg.profiles[0].categories = {"Hobbies": "Expenses:Hobbies"}
        cs.save_monarch(db_path, cfg, replace_collections=True)
        assert cs.get_category_map(db_path, "studio") == {"Hobbies": "Expenses:Hobbies"}


class TestFidelityRepointAfterConversion:
    def _fidelity_rule(self, db_path, category, subcategory):
        return next(
            r for r in cs.list_transaction_rules(db_path)
            if r["source"] == cs.FIDELITY_SOURCE
            and [c["value"] for c in r["conditions"]] == [category, subcategory]
        )

    def test_an_untouched_seed_rule_follows_the_converted_category(self, tmp_path):
        db_path = conversion_db(tmp_path)
        monarch_book_rule(db_path, "Groceries", "Expenses:Personal-Expense")
        monarch_book_rule(db_path, "Rent", "Expenses:Rent")
        coffee = self._fidelity_rule(db_path, "Food", "Restaurants, convenience & coffee")
        mortgage = self._fidelity_rule(db_path, "Home", "Mortgage & Rent")
        cs.update_transaction_rule(
            db_path, mortgage["id"], source=cs.FIDELITY_SOURCE,
            conditions=mortgage["conditions"], actions=mortgage["actions"],
            note="mine",
        )
        result = apply_proposal(db_path)
        assert result["fidelity_repointed"] == 1

        groceries = self._fidelity_rule(db_path, "Food", "Groceries")
        assert groceries["actions"] == [
            {"type": "category", "category_id": seed_category_for(db_path, "Groceries")},
        ]
        assert groceries["origin"] == "migrated"
        # A pair whose Monarch name was not converted stays seeded.
        assert self._fidelity_rule(
            db_path, "Food", "Restaurants, convenience & coffee",
        ) == coffee
        # An edited seed rule is the user's, and is left alone.
        kept = self._fidelity_rule(db_path, "Home", "Mortgage & Rent")
        assert (kept["origin"], kept["actions"]) == ("user", mortgage["actions"])


# =============================================================================
# Tax identity and VAT fields (money-currencies-and-eu-invoice-content, Stage 6)
# =============================================================================


PL_NIP = "5260000005"  # checksum-valid, made up
PL_TOML = """\
default_entity = "jdg"

[companies.jdg]
name = "JDG Sample"
jurisdiction = "PL"
tax_id = 5260000005
vat_id = "PL5260000005"
vat_status = "exempt_subjective"
exemption_basis = "art. 113 ust. 1 ustawy o VAT"
number_pattern = "FV/{seq}/{yyyy}"
bank_iban = "PL00123456780000000000000000"  # fabricated, check digits 00: private-data-ok
bank_swift = "ABCDPLPW"
business_start = "2027-06-01"

[clients.alpine]
name = "Sample Foundation"
country = "CH"
tax_id = "CHE-123.456.789"
is_business = true
currency = "USD"
invoice_language = "pl-en"

[clients.home]
name = "Home Client"
country = "PL"
tax_id = "1234563218"
is_business = false
vat_treatment = "zw"

[services.consulting]
display_name = "Consulting"
rate = 125.0
vat_rate = "23"
unit = "h"
pkwiu = "62.02.30.0"
ryczalt_rate = 12
"""


def _pl_cfg():
    return cs.invoicing_config_from_toml_dict(tomli.loads(PL_TOML))


class TestTaxIdentityRoundTrip:
    def test_every_field_survives_save_and_load(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.save_invoicing(db_path, _pl_cfg())
        cfg = cs.load_invoicing(db_path)
        jdg = cfg.companies["jdg"]
        assert (jdg.jurisdiction, jdg.tax_id, jdg.vat_id, jdg.vat_status) == (
            "PL", PL_NIP, "PL5260000005", "exempt_subjective",
        )
        assert jdg.exemption_basis == "art. 113 ust. 1 ustawy o VAT"
        assert jdg.number_pattern == "FV/{seq}/{yyyy}"
        assert (jdg.bank_iban, jdg.bank_swift) == ("PL00123456780000000000000000", "ABCDPLPW")  # private-data-ok
        assert jdg.business_start == "2027-06-01"
        alpine = cfg.clients["alpine"]
        assert (alpine.country, alpine.tax_id, alpine.vat_id, alpine.is_business) == (
            "CH", "CHE-123.456.789", "", True,
        )
        assert (alpine.currency, alpine.vat_treatment, alpine.invoice_language) == ("USD", "", "pl-en")
        home = cfg.clients["home"]
        assert (home.is_business, home.vat_treatment, home.invoice_language) == (False, "zw", "en")
        svc = cfg.services["consulting"]
        assert (svc.vat_rate, svc.unit, svc.pkwiu, svc.ryczalt_rate) == ("23", "h", "62.02.30.0", "12")

    def test_toml_export_round_trips_and_omits_defaults(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.save_invoicing(db_path, _pl_cfg())
        out = cs.invoicing_to_toml_dict(cs.load_invoicing(db_path))
        assert out["companies"]["jdg"]["tax_id"] == PL_NIP
        assert out["clients"]["home"]["is_business"] is False
        assert "is_business" not in out["clients"]["alpine"]
        assert "invoice_language" not in out["clients"]["home"]
        assert out["services"]["consulting"]["ryczalt_rate"] == "12"
        again = cs.invoicing_to_toml_dict(cs.invoicing_config_from_toml_dict(out))
        assert again == out

    def test_an_entity_without_the_fields_exports_as_before(self):
        cfg = cs.invoicing_config_from_toml_dict(tomli.loads(INVOICING_TOML))
        out = cs.invoicing_to_toml_dict(cfg)
        for name in ("jurisdiction", "tax_id", "number_pattern", "business_start"):
            assert name not in out["companies"]["ochotona"]
        for name in ("country", "is_business", "invoice_language", "currency"):
            assert name not in out["clients"]["acme"]
        for name in ("vat_rate", "unit", "pkwiu", "ryczalt_rate"):
            assert name not in out["services"]["consulting"]

    def test_the_legacy_toml_parser_reads_them_too(self, tmp_path):
        from istota.money.core.invoicing import parse_invoicing_config

        path = tmp_path / "invoicing.toml"
        path.write_text(PL_TOML)
        cfg = parse_invoicing_config(path)
        assert cfg.companies["jdg"].tax_id == PL_NIP
        assert cfg.clients["home"].is_business is False
        assert cfg.services["consulting"].ryczalt_rate == "12"

    def test_an_old_database_gains_the_columns_with_defaults(self, tmp_path):
        db_path = tmp_path / "money.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute("""CREATE TABLE invoicing_clients (
                key TEXT PRIMARY KEY, name TEXT NOT NULL, address TEXT, email TEXT,
                terms TEXT, ar_account TEXT, entity TEXT,
                schedule TEXT NOT NULL DEFAULT 'on-demand',
                schedule_day INTEGER NOT NULL DEFAULT 1,
                reminder_days INTEGER NOT NULL DEFAULT 3, notifications TEXT,
                days_until_overdue INTEGER NOT NULL DEFAULT 0,
                ledger_posting INTEGER NOT NULL DEFAULT 1,
                bundles_json TEXT NOT NULL DEFAULT '[]',
                separate_json TEXT NOT NULL DEFAULT '[]'
            )""")
            conn.execute("INSERT INTO invoicing_clients(key, name) VALUES ('acme', 'Acme')")
        client = cs.load_invoicing(db_path).clients["acme"]
        assert (client.is_business, client.invoice_language, client.currency) == (True, "en", "")


class TestTaxIdentityGranular:
    def test_a_stored_nip_loses_its_dashes_when_only_the_jurisdiction_or_country_changes(
        self, tmp_path,
    ):
        db_path = tmp_path / "money.db"
        cs.upsert_company(db_path, "llc", name="LLC", tax_id="526-000-00-05")
        cs.upsert_client(db_path, "krak", name="K", tax_id="526-000-00-05")
        assert cs.load_invoicing(db_path).companies["llc"].tax_id == "526-000-00-05"

        cs.upsert_company(db_path, "llc", jurisdiction="PL")
        cs.upsert_client(db_path, "krak", country="PL")

        config = cs.load_invoicing(db_path)
        assert config.companies["llc"].tax_id == PL_NIP
        assert config.clients["krak"].tax_id == PL_NIP

    def test_upsert_writes_and_reports_noop(self, tmp_path):
        db_path = tmp_path / "money.db"
        comp, state = cs.upsert_company(
            db_path, "jdg", name="JDG", jurisdiction="pl", tax_id="526-000-00-05",
            vat_status="exempt_subjective",
        )
        assert state == "created"
        assert (comp.jurisdiction, comp.tax_id) == ("PL", PL_NIP)
        assert cs.upsert_company(db_path, "jdg", tax_id=PL_NIP)[1] == "noop"
        assert cs.upsert_company(db_path, "jdg", bank_swift="ABCDPLPW")[1] == "updated"

        client, _ = cs.upsert_client(db_path, "alpine", name="S", country="ch", currency="usd",
                                     is_business=False, invoice_language="pl")
        assert (client.country, client.currency, client.is_business) == ("CH", "USD", False)
        assert cs.upsert_client(db_path, "alpine", is_business=False)[1] == "noop"
        assert cs.load_invoicing(db_path).clients["alpine"].is_business is False

        svc, _ = cs.upsert_service(db_path, "consulting", display_name="C", rate=1,
                                   pkwiu="62.02.30.0", ryczalt_rate="8.5", vat_rate="8")
        assert (svc.pkwiu, svc.ryczalt_rate, svc.vat_rate) == ("62.02.30.0", "8.5", "8")

    @pytest.mark.parametrize("fields,where", [
        ({"jurisdiction": "DE"}, "jurisdiction"),
        ({"jurisdiction": "PL", "tax_id": "5260000000"}, "tax_id"),
        ({"vat_status": "exempt"}, "vat_status"),
        ({"vat_id": "PL5260000000"}, "vat_id"),
        ({"business_start": "2027-13-01"}, "business_start"),
        ({"bank_iban": 12}, "bank_iban"),
    ])
    def test_entity_refusals(self, tmp_path, fields, where):
        with pytest.raises(ValueError, match=where):
            cs.upsert_company(tmp_path / "money.db", "jdg", name="JDG", **fields)

    def test_a_us_entity_keeps_its_own_tax_id_and_can_go_back_to_none(self, tmp_path):
        db_path = tmp_path / "money.db"
        cs.upsert_company(db_path, "llc", name="LLC", tax_id="12-3456789")
        comp, state = cs.upsert_company(db_path, "llc", jurisdiction="us")
        assert (state, comp.jurisdiction, comp.tax_id) == ("updated", "US", "12-3456789")
        cs.save_invoicing(db_path, cs.load_invoicing(db_path))
        assert cs.load_invoicing(db_path).companies["llc"].jurisdiction == "US"
        assert cs.upsert_company(db_path, "llc", jurisdiction="")[0].jurisdiction == ""

    def test_a_nip_is_checked_only_for_a_polish_entity(self, tmp_path):
        db_path = tmp_path / "money.db"
        comp, _ = cs.upsert_company(db_path, "llc", name="LLC", tax_id="12-3456789")
        assert comp.tax_id == "12-3456789"
        with pytest.raises(ValueError, match="tax_id"):
            cs.upsert_company(db_path, "llc", jurisdiction="PL")

    @pytest.mark.parametrize("fields,where", [
        ({"country": "EU"}, "country"),
        ({"country": "PL", "tax_id": "1234563210"}, "tax_id"),
        ({"vat_id": "DE1"}, "vat_id"),
        ({"is_business": 1}, "is_business"),
        ({"currency": "ZL"}, "currency"),
        ({"vat_treatment": "np"}, "vat_treatment"),
        ({"invoice_language": "de"}, "invoice_language"),
    ])
    def test_client_refusals(self, tmp_path, fields, where):
        with pytest.raises(ValueError, match=where):
            cs.upsert_client(tmp_path / "money.db", "acme", name="Acme", **fields)

    def test_a_foreign_tax_id_is_free_text(self, tmp_path):
        client, _ = cs.upsert_client(tmp_path / "money.db", "alpine", name="S", country="CH",
                                     tax_id="CHE-123.456.789")
        assert client.tax_id == "CHE-123.456.789"

    @pytest.mark.parametrize("fields,where", [
        ({"vat_rate": "7"}, "vat_rate"),
        ({"pkwiu": "62-02"}, "pkwiu"),
        ({"ryczalt_rate": "13"}, "ryczalt_rate"),
        ({"unit": "x" * 40}, "unit"),
    ])
    def test_service_refusals(self, tmp_path, fields, where):
        with pytest.raises(ValueError, match=where):
            cs.upsert_service(tmp_path / "money.db", "svc", display_name="S", rate=1, **fields)

    def test_the_bulk_save_refuses_an_invalid_nip(self, tmp_path):
        cfg = _pl_cfg()
        cfg.companies["jdg"].tax_id = "5260000000"
        with pytest.raises(ValueError, match="tax_id"):
            cs.save_invoicing(tmp_path / "money.db", cfg)
