"""Tests for money._migrate — legacy TOML → DB importer."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from istota.money import _migrate, config_store
from istota.money.cli import UserContext
from istota.money.core.models import EarnerInputs


INVOICING_TOML = """\
accounting_path = "."
next_invoice_number = 100

[companies.acme]
name = "Acme"

[clients.foo]
name = "Foo Corp"
terms = 30

[services.dev]
display_name = "Dev"
rate = 100
"""


TAX_TOML = """\
[tax]
filing_status = "mfj"
tax_year = 2026

[tax.w2]
income = 50000

[tax.rates]
federal_standard_deduction = 30000
"""


MONARCH_TOML = """\
[monarch.sync]
lookback_days = 45

[monarch.profiles.acme]
ledger = "acme"

[monarch.profiles.acme.tags]
include = ["Biz"]
"""


def _make_ctx(workspace: Path) -> UserContext:
    """Build a UserContext rooted at ``workspace`` with the default layout."""
    data_dir = workspace / "money"
    return UserContext(
        data_dir=data_dir,
        ledgers=[],
        db_path=data_dir / "data" / "money.db",
    )


def _write_workspace_config(workspace: Path, filename: str, body: str) -> Path:
    cfg_dir = workspace / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    target = cfg_dir / filename
    target.write_text(body)
    return target


def _write_data_dir_config(workspace: Path, filename: str, body: str) -> Path:
    cfg_dir = workspace / "money" / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    target = cfg_dir / filename
    target.write_text(body)
    return target


class TestEnsureInitialised:
    def test_creates_dirs_and_db(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        _migrate.ensure_initialised(ctx)
        assert (tmp_path / "money" / "data").is_dir()
        assert (tmp_path / "money" / "ledgers").is_dir()
        assert (tmp_path / "money" / "data" / "money.db").is_file()
        assert config_store.get_meta(ctx.db_path, "schema_version") == "1"

    def test_db_is_born_wal(self, tmp_path):
        # config_store owns first-touch of money.db (before money.db.init_db),
        # so it must set WAL — the DB now lives on local disk and the other
        # module DBs are WAL from creation (ISSUE-157 invariant).
        ctx = _make_ctx(tmp_path)
        _migrate.ensure_initialised(ctx)
        conn = sqlite3.connect(ctx.db_path)
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        finally:
            conn.close()

    def test_idempotent(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        _migrate.ensure_initialised(ctx)
        _migrate.ensure_initialised(ctx)


class TestMigrateInvoicing:
    def test_imports_workspace_config(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        toml_path = _write_workspace_config(tmp_path, "invoicing.toml", INVOICING_TOML)
        _migrate.ensure_initialised(ctx)

        loaded = config_store.load_invoicing(ctx.db_path)
        assert loaded.next_invoice_number == 100
        assert "foo" in loaded.clients
        assert "dev" in loaded.services

        assert not toml_path.exists()
        renamed = toml_path.with_name("invoicing.toml.imported")
        assert renamed.exists()
        assert config_store.get_meta(
            ctx.db_path, "invoicing_legacy_imported_at",
        ) is not None

    def test_data_dir_config_takes_precedence(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        # Both locations have an invoicing.toml; data_dir wins.
        _write_workspace_config(
            tmp_path, "invoicing.toml",
            'next_invoice_number = 1\n[clients.workspace_only]\nname = "WS"\n',
        )
        _write_data_dir_config(tmp_path, "invoicing.toml", INVOICING_TOML)
        _migrate.ensure_initialised(ctx)
        loaded = config_store.load_invoicing(ctx.db_path)
        assert "foo" in loaded.clients
        assert "workspace_only" not in loaded.clients

    def test_idempotent_doesnt_reimport(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        toml_path = _write_workspace_config(
            tmp_path, "invoicing.toml", INVOICING_TOML,
        )
        _migrate.ensure_initialised(ctx)
        # Drop the .imported marker back to the live name; a second run should
        # see the sentinel and not touch it.
        renamed = toml_path.with_name("invoicing.toml.imported")
        renamed.rename(toml_path)
        toml_path.write_text(
            'next_invoice_number = 999\n[clients.bar]\nname = "Bar"\n'
        )
        _migrate.ensure_initialised(ctx)
        loaded = config_store.load_invoicing(ctx.db_path)
        assert loaded.next_invoice_number == 100
        assert "bar" not in loaded.clients
        # File was left in place because the sentinel is set.
        assert toml_path.exists()


class TestMigrateTax:
    def test_imports(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        _write_workspace_config(tmp_path, "tax.toml", TAX_TOML)
        _migrate.ensure_initialised(ctx)
        loaded = config_store.load_tax(ctx.db_path)
        assert loaded.tax_year == 2026
        # A legacy file's W-2 on a joint return was the spouse's.
        assert loaded.spouse.wages == 50000
        assert loaded.you.wages == 0
        assert loaded.federal_standard_deduction == 30000


class TestMigrateMonarch:
    def test_imports(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        _write_workspace_config(tmp_path, "monarch.toml", MONARCH_TOML)
        _migrate.ensure_initialised(ctx)
        loaded = config_store.load_monarch(ctx.db_path)
        assert loaded.sync.lookback_days == 45
        assert any(p.name == "acme" for p in loaded.profiles)


class TestPerSectionIndependence:
    def test_only_monarch_present(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        _write_workspace_config(tmp_path, "monarch.toml", MONARCH_TOML)
        _migrate.ensure_initialised(ctx)

        assert config_store.get_meta(
            ctx.db_path, "monarch_legacy_imported_at"
        ) is not None
        assert config_store.get_meta(
            ctx.db_path, "invoicing_legacy_imported_at"
        ) is None
        assert config_store.get_meta(
            ctx.db_path, "tax_legacy_imported_at"
        ) is None

    def test_all_three_present(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        _write_workspace_config(tmp_path, "invoicing.toml", INVOICING_TOML)
        _write_workspace_config(tmp_path, "tax.toml", TAX_TOML)
        _write_workspace_config(tmp_path, "monarch.toml", MONARCH_TOML)
        _migrate.ensure_initialised(ctx)
        for section in ("invoicing", "tax", "monarch"):
            assert config_store.get_meta(
                ctx.db_path, f"{section}_legacy_imported_at",
            ) is not None


class TestDbAlreadyPopulated:
    def test_skips_when_db_has_data(self, tmp_path, caplog):
        ctx = _make_ctx(tmp_path)
        # Pre-populate via the API path.
        config_store.upsert_client(ctx.db_path, "preexisting", name="Pre")
        toml_path = _write_workspace_config(
            tmp_path, "invoicing.toml", INVOICING_TOML,
        )
        with caplog.at_level("WARNING"):
            _migrate.ensure_initialised(ctx)
        assert "money_legacy_present_but_db_populated" in caplog.text
        loaded = config_store.load_invoicing(ctx.db_path)
        assert "preexisting" in loaded.clients
        assert "foo" not in loaded.clients
        # Sentinel NOT set, file NOT renamed.
        assert toml_path.exists()
        assert config_store.get_meta(
            ctx.db_path, "invoicing_legacy_imported_at",
        ) is None


class TestMissingFiles:
    def test_no_files_no_op(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        result = _migrate.migrate_legacy_workspace_config(ctx)
        assert result is None


class TestSentinelLifecycle:
    """Mulder P0: sentinel only set after successful import; lock cleared on failure."""

    @pytest.mark.parametrize("error", [
        config_store.RulesNotMigratedError(),
        config_store.ProfileWithoutLedgerError("monarch profile p has no ledger"),
    ])
    def test_a_monarch_import_the_rules_cannot_take_yet_is_deferred(
        self, tmp_path, monkeypatch, error,
    ):
        """ISSUE-1280: a refusal from the rule store is no reason to fail
        every money call; the import is retried on a later one."""
        ctx = _make_ctx(tmp_path)
        toml_path = _write_workspace_config(tmp_path, "monarch.toml", MONARCH_TOML)

        def refuse(db_path, parsed):
            raise error

        monkeypatch.setitem(_migrate._IMPORTERS, "monarch", refuse)
        _migrate.ensure_initialised(ctx)

        assert config_store.get_meta(ctx.db_path, "monarch_legacy_imported_at") is None
        assert config_store.get_meta(ctx.db_path, "_migrate_lock_monarch") is None
        assert toml_path.exists()

    def test_sentinel_not_set_when_import_fails(self, tmp_path, monkeypatch):
        """If the importer raises, the real sentinel must NOT be set, so the
        next run can retry instead of being permanently locked out."""
        ctx = _make_ctx(tmp_path)
        toml_path = _write_workspace_config(tmp_path, "invoicing.toml", INVOICING_TOML)

        from istota.money import _migrate, config_store

        def boom(db_path, parsed):
            raise RuntimeError("synthetic save failure")

        monkeypatch.setitem(_migrate._IMPORTERS, "invoicing", boom)
        with pytest.raises(RuntimeError):
            _migrate.ensure_initialised(ctx)

        assert config_store.get_meta(
            ctx.db_path, "invoicing_legacy_imported_at",
        ) is None
        # And the lock has been cleared so a retry is possible.
        assert config_store.get_meta(
            ctx.db_path, "_migrate_lock_invoicing",
        ) is None
        # File still on disk for the retry.
        assert toml_path.exists()

    def test_sentinel_set_after_successful_import(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        _write_workspace_config(tmp_path, "invoicing.toml", INVOICING_TOML)
        from istota.money import config_store
        _migrate.ensure_initialised(ctx)
        assert config_store.get_meta(
            ctx.db_path, "invoicing_legacy_imported_at",
        ) is not None
        assert config_store.get_meta(
            ctx.db_path, "_migrate_lock_invoicing",
        ) is None


_OVERRIDE_LEDGER = """\
;; operator override
option "title" "Override"
option "operating_currency" "EUR"

2010-01-01 open Assets:Override EUR
"""


@pytest.fixture
def seed_ctx(tmp_path, monkeypatch):
    """A clean UserContext with default-ledger seeding enabled."""
    monkeypatch.delenv("ISTOTA_MONEY_SKIP_DEFAULT_SEED", raising=False)
    return _make_ctx(tmp_path)


class TestSeedDefaultLedger:
    def test_seeds_bundled_template_into_empty_workspace(self, seed_ctx):
        result = _migrate.seed_default_ledger(seed_ctx)
        assert result is not None
        assert result["source"] == _migrate._BUNDLED_LEDGER_LABEL
        target = Path(seed_ctx.data_dir) / "ledgers" / "main.beancount"
        assert target.is_file()
        body = target.read_text()
        assert "operating_currency" in body
        assert "USD" in body
        assert "Equity:Opening-Balances" in body

    def test_writes_sentinel_on_success(self, seed_ctx):
        _migrate.seed_default_ledger(seed_ctx)
        assert config_store.get_meta(
            seed_ctx.db_path, _migrate._DEFAULT_LEDGER_SENTINEL_KEY,
        ) is not None

    def test_second_run_is_noop(self, seed_ctx):
        first = _migrate.seed_default_ledger(seed_ctx)
        assert first is not None
        target = Path(seed_ctx.data_dir) / "ledgers" / "main.beancount"
        first_mtime = target.stat().st_mtime_ns
        second = _migrate.seed_default_ledger(seed_ctx)
        assert second is None
        # File untouched.
        assert target.stat().st_mtime_ns == first_mtime

    def test_skips_when_ledger_already_present(self, seed_ctx):
        ledgers_dir = Path(seed_ctx.data_dir) / "ledgers"
        ledgers_dir.mkdir(parents=True, exist_ok=True)
        existing = ledgers_dir / "user.beancount"
        existing.write_text("; user-authored\n")
        result = _migrate.seed_default_ledger(seed_ctx)
        assert result is None
        # Sentinel still written so we don't re-probe forever.
        assert config_store.get_meta(
            seed_ctx.db_path, _migrate._DEFAULT_LEDGER_SENTINEL_KEY,
        ) is not None
        # User file untouched, no main.beancount created.
        assert existing.read_text() == "; user-authored\n"
        assert not (ledgers_dir / "main.beancount").exists()

    def test_per_user_override_wins_over_bundled(self, seed_ctx):
        override = Path(seed_ctx.data_dir) / "config" / "main.beancount"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text(_OVERRIDE_LEDGER)
        result = _migrate.seed_default_ledger(seed_ctx)
        assert result is not None
        assert result["source"] == str(override)
        target = Path(seed_ctx.data_dir) / "ledgers" / "main.beancount"
        assert target.read_text() == _OVERRIDE_LEDGER

    def test_workspace_override_beats_bundled(self, seed_ctx, tmp_path):
        # In the default workspace layout, data_dir.parent == workspace_root.
        override = tmp_path / "config" / "main.beancount"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text(_OVERRIDE_LEDGER)
        result = _migrate.seed_default_ledger(seed_ctx)
        assert result is not None
        assert result["source"] == str(override)
        target = Path(seed_ctx.data_dir) / "ledgers" / "main.beancount"
        assert target.read_text() == _OVERRIDE_LEDGER

    def test_data_dir_override_wins_over_workspace_override(
        self, seed_ctx, tmp_path,
    ):
        primary = Path(seed_ctx.data_dir) / "config" / "main.beancount"
        primary.parent.mkdir(parents=True, exist_ok=True)
        primary.write_text(_OVERRIDE_LEDGER)
        secondary = tmp_path / "config" / "main.beancount"
        secondary.parent.mkdir(parents=True, exist_ok=True)
        secondary.write_text("; wrong\n")
        result = _migrate.seed_default_ledger(seed_ctx)
        assert result is not None
        assert result["source"] == str(primary)
        target = Path(seed_ctx.data_dir) / "ledgers" / "main.beancount"
        assert target.read_text() == _OVERRIDE_LEDGER

    def test_env_opt_out_disables_seeding(self, seed_ctx, monkeypatch):
        monkeypatch.setenv("ISTOTA_MONEY_SKIP_DEFAULT_SEED", "1")
        result = _migrate.seed_default_ledger(seed_ctx)
        assert result is None
        assert not (Path(seed_ctx.data_dir) / "ledgers" / "main.beancount").exists()
        # No sentinel — clearing the env var lets seeding run later.
        assert config_store.get_meta(
            seed_ctx.db_path, _migrate._DEFAULT_LEDGER_SENTINEL_KEY,
        ) is None

    def test_missing_bundled_does_not_lock_out(self, seed_ctx, monkeypatch):
        monkeypatch.setattr(
            _migrate, "_read_bundled_default_ledger", lambda: None,
        )
        result = _migrate.seed_default_ledger(seed_ctx)
        assert result is None
        # No sentinel — operator drop-in later should still seed.
        assert config_store.get_meta(
            seed_ctx.db_path, _migrate._DEFAULT_LEDGER_SENTINEL_KEY,
        ) is None

        override = Path(seed_ctx.data_dir) / "config" / "main.beancount"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text(_OVERRIDE_LEDGER)
        result = _migrate.seed_default_ledger(seed_ctx)
        assert result is not None
        assert result["source"] == str(override)


class TestEnsureInitialisedSeedsLedger:
    def test_seeds_when_no_legacy_toml(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ISTOTA_MONEY_SKIP_DEFAULT_SEED", raising=False)
        ctx = _make_ctx(tmp_path)
        _migrate.ensure_initialised(ctx)
        target = Path(ctx.data_dir) / "ledgers" / "main.beancount"
        assert target.is_file()
        assert config_store.get_meta(
            ctx.db_path, _migrate._DEFAULT_LEDGER_SENTINEL_KEY,
        ) is not None

    def test_legacy_toml_import_and_ledger_seed_coexist(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.delenv("ISTOTA_MONEY_SKIP_DEFAULT_SEED", raising=False)
        ctx = _make_ctx(tmp_path)
        _write_workspace_config(tmp_path, "invoicing.toml", INVOICING_TOML)
        _migrate.ensure_initialised(ctx)
        # Legacy import ran.
        assert config_store.get_meta(
            ctx.db_path, "invoicing_legacy_imported_at",
        ) is not None
        # Ledger seed also ran.
        assert (Path(ctx.data_dir) / "ledgers" / "main.beancount").is_file()


class TestBackfillTransactionIds:
    def _ctx_with_ledger(self, workspace: Path) -> UserContext:
        data_dir = workspace / "money"
        ledgers_dir = data_dir / "ledgers"
        ledgers_dir.mkdir(parents=True, exist_ok=True)
        ledger = ledgers_dir / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food\n\n"
            '2024-02-01 * "Acme" "Coffee"\n'
            "  Expenses:Food   5.00 USD\n"
            "  Assets:Bank:Checking\n"
        )
        return UserContext(
            data_dir=data_dir,
            ledgers=[{"name": "main", "path": ledger}],
            db_path=data_dir / "data" / "money.db",
        )

    def test_stamps_and_sets_sentinel(self, tmp_path):
        ctx = self._ctx_with_ledger(tmp_path)
        config_store.init_db(ctx.db_path)

        result = _migrate.backfill_transaction_ids(ctx)
        assert result == {"stamped": 1}
        assert config_store.get_meta(ctx.db_path, _migrate._IDS_BACKFILLED_SENTINEL_KEY)

        # ledger now has the id
        assert 'id: "' in ctx.ledgers[0]["path"].read_text()

    def test_idempotent_via_sentinel(self, tmp_path):
        ctx = self._ctx_with_ledger(tmp_path)
        config_store.init_db(ctx.db_path)
        _migrate.backfill_transaction_ids(ctx)
        # second call short-circuits on the sentinel
        assert _migrate.backfill_transaction_ids(ctx) is None

    def test_skips_when_env_set(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_MONEY_SKIP_ID_BACKFILL", "1")
        ctx = self._ctx_with_ledger(tmp_path)
        config_store.init_db(ctx.db_path)
        assert _migrate.backfill_transaction_ids(ctx) is None
        assert 'id: "' not in ctx.ledgers[0]["path"].read_text()


class TestBackfillWorkEntryIds:
    def _ctx(self, workspace: Path) -> UserContext:
        data_dir = workspace / "money"
        (data_dir / "data").mkdir(parents=True, exist_ok=True)
        return UserContext(
            data_dir=data_dir,
            ledgers=[],
            db_path=data_dir / "data" / "money.db",
        )

    def _write_legacy_entry(self, ctx: UserContext) -> Path:
        work_dir = Path(ctx.data_dir) / "invoices" / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        year = work_dir / "2026.toml"
        year.write_text(
            '[[entries]]\ndate = 2026-03-01\nclient = "acme"\nservice = "dev"\nqty = 8\n'
        )
        return year

    def test_stamps_legacy_entries(self, tmp_path):
        ctx = self._ctx(tmp_path)
        year = self._write_legacy_entry(ctx)
        assert _migrate.backfill_work_entry_ids(ctx) == 1
        assert "uid = " in year.read_text()

    def test_idempotent(self, tmp_path):
        ctx = self._ctx(tmp_path)
        self._write_legacy_entry(ctx)
        _migrate.backfill_work_entry_ids(ctx)
        assert _migrate.backfill_work_entry_ids(ctx) == 0

    def test_no_work_entries_is_a_noop(self, tmp_path):
        assert _migrate.backfill_work_entry_ids(self._ctx(tmp_path)) == 0

    def test_failure_is_not_fatal(self, tmp_path, monkeypatch):
        ctx = self._ctx(tmp_path)
        monkeypatch.setattr(
            "istota.money.work.backfill_work_ids",
            lambda _d: (_ for _ in ()).throw(OSError("boom")),
        )
        assert _migrate.backfill_work_entry_ids(ctx) == 0

    def test_runs_from_ensure_initialised(self, tmp_path):
        ctx = self._ctx(tmp_path)
        year = self._write_legacy_entry(ctx)
        _migrate.ensure_initialised(ctx)
        # Stamped, imported, then renamed aside by the import.
        assert not year.exists()
        assert "uid = " in year.with_name(year.name + ".migrated").read_text()


MONARCH_TOML_BAD_ACCOUNT = """\
[monarch.sync]
lookback_days = 45
default_account = "Assets:Bank (Checking)"
"""


class TestMigrateRejectedContent:
    """A legacy file the importer refuses must not take the module down.

    `ensure_initialised` runs on every money call, so a raise here would make
    the module unusable for that user until somebody edited a file nothing had
    told them about.
    """

    def test_a_rejected_file_is_skipped_not_fatal(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        path = _write_workspace_config(
            tmp_path, "monarch.toml", MONARCH_TOML_BAD_ACCOUNT,
        )
        _migrate.ensure_initialised(ctx)

        assert config_store.get_meta(
            ctx.db_path, "monarch_legacy_imported_at",
        ) is None
        assert path.exists(), "the legacy file stays put so it can be corrected"
        assert config_store.load_monarch(ctx.db_path).sync.default_account == (
            "Assets:Bank:Checking"
        )

    @pytest.mark.parametrize("line", [
        "tax_year = 0", 'filing_status = "MFJ"', 'state = "ZZ"',
    ])
    def test_a_tax_file_with_an_unusable_value_is_rejected(self, tmp_path, line):
        # ISSUE-1055: the file sits in the workspace, which a task can write.
        ctx = _make_ctx(tmp_path)
        path = _write_workspace_config(tmp_path, "tax.toml", f"[tax]\n{line}\n")

        _migrate.ensure_initialised(ctx)

        assert config_store.get_meta(ctx.db_path, "tax_legacy_imported_at") is None
        assert path.exists()
        stored = config_store.load_tax(ctx.db_path)
        assert stored.tax_year != 0 and stored.filing_status in config_store.FILING_STATUSES
        assert stored.state != "ZZ"

    def test_a_tax_file_with_a_non_finite_amount_is_rejected(self, tmp_path):
        # Stored, an infinite amount breaks every estimate read (#1044).
        ctx = _make_ctx(tmp_path)
        _write_workspace_config(
            tmp_path, "tax.toml", "[tax.safe_harbor]\nprior_year_agi = inf\n",
        )

        _migrate.ensure_initialised(ctx)

        assert config_store.get_meta(ctx.db_path, "tax_legacy_imported_at") is None
        assert config_store.load_tax(ctx.db_path).prior_year_agi is None

    def test_the_corrected_file_imports_on_the_next_run(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        path = _write_workspace_config(
            tmp_path, "monarch.toml", MONARCH_TOML_BAD_ACCOUNT,
        )
        _migrate.ensure_initialised(ctx)
        path.write_text(MONARCH_TOML)
        _migrate.ensure_initialised(ctx)

        assert config_store.load_monarch(ctx.db_path).sync.lookback_days == 45


class TestMigrateRejectionIsRemembered:
    """A file that will never be corrected must stop being retried.

    `ensure_initialised` runs on every money call, so an unbounded retry is a
    re-parse plus a rolled-back write plus a warning on every skill invocation
    and every web request, forever.
    """

    def _warnings(self, caplog):
        return [r for r in caplog.records if "money_legacy_rejected" in r.getMessage()]

    def test_a_rejected_file_is_not_retried_while_it_is_unchanged(
        self, tmp_path, caplog,
    ):
        import logging

        ctx = _make_ctx(tmp_path)
        _write_workspace_config(tmp_path, "monarch.toml", MONARCH_TOML_BAD_ACCOUNT)
        with caplog.at_level(logging.WARNING):
            _migrate.ensure_initialised(ctx)
            first = len(self._warnings(caplog))
            _migrate.ensure_initialised(ctx)
            _migrate.ensure_initialised(ctx)
            assert len(self._warnings(caplog)) == first == 1

    def test_any_other_valueerror_is_not_swallowed(self, tmp_path):
        """Only an account the validator refuses is content. A coercion failure
        or a JSONDecodeError is a defect and must stay visible."""
        from unittest.mock import patch

        def _raise(db_path, data):
            raise ValueError("int() argument must be a string")

        ctx = _make_ctx(tmp_path)
        _write_workspace_config(tmp_path, "monarch.toml", MONARCH_TOML)
        with patch.dict(_migrate._IMPORTERS, {"monarch": _raise}), \
             pytest.raises(ValueError, match=r"int\(\)"):
            _migrate.ensure_initialised(ctx)


class TestMigrateRefusesAnOutsideInvoiceOutput:
    """ISSUE-775: a task can plant `config/invoicing.toml` for a user with no
    invoicing rows, so the one-time import applies the settings page's rule."""

    @pytest.mark.parametrize("value", ["/srv/elsewhere", "../elsewhere"])
    def test_the_file_is_refused_and_remembered(self, tmp_path, caplog, value):
        import logging

        ctx = _make_ctx(tmp_path)
        _write_workspace_config(
            tmp_path, "invoicing.toml", f'invoice_output = "{value}"\n{INVOICING_TOML}',
        )
        with caplog.at_level(logging.WARNING):
            _migrate.ensure_initialised(ctx)
        assert not config_store.has_invoicing_data(ctx.db_path)
        assert config_store.load_invoicing(ctx.db_path).invoice_output != value
        assert any("money_legacy_rejected" in r.getMessage() for r in caplog.records)


class TestMigrateDoesNotClobberStoredConfig:
    def test_a_hand_set_global_mapping_survives_a_legacy_import(self, tmp_path):
        """The importer replaces the global maps wholesale, so a mapping set
        before the one-time import would otherwise be deleted in silence."""
        ctx = _make_ctx(tmp_path)
        config_store.init_db(ctx.db_path)
        config_store.set_category_map_entry(
            ctx.db_path, None, "Internet Services (Reimbursed)",
            "Expenses:Internet-Services",
        )
        _write_workspace_config(tmp_path, "monarch.toml", MONARCH_TOML)
        _migrate.ensure_initialised(ctx)

        assert config_store.get_category_map(ctx.db_path, None) == {
            "Internet Services (Reimbursed)": "Expenses:Internet-Services",
        }


# =============================================================================
# The one W-2 and the page's saved inputs → one set of figures per spouse
# =============================================================================


def _seed_legacy_tax(db_path: Path, settings: dict, blob=None) -> None:
    """Write tax rows the way the store held them before each spouse had keys.

    ``blob`` is the taxes page's ``tax_inputs`` row: a dict, raw text, or None
    for no row.
    """
    from istota.money.db import init_db as tracking_init_db

    db_path.parent.mkdir(parents=True, exist_ok=True)
    config_store.init_db(db_path)
    tracking_init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        for key, value in settings.items():
            conn.execute(
                "INSERT INTO tax_settings(key, value) VALUES (?, ?)",
                (key, json.dumps(value)),
            )
        if blob is not None:
            conn.execute(
                "INSERT INTO kv_store(key, value) VALUES ('tax_inputs', ?)",
                (blob if isinstance(blob, str) else json.dumps(blob),),
            )


def _settings(db_path: Path) -> dict:
    with sqlite3.connect(db_path) as conn:
        return {
            key: json.loads(value)
            for key, value in conn.execute("SELECT key, value FROM tax_settings")
        }


def _blob_rows(db_path: Path) -> int:
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM kv_store WHERE key = 'tax_inputs'",
        ).fetchone()[0]


_LEGACY_W2 = {
    "w2.income": 90_000,
    "w2.federal_withholding": 12_000,
    "w2.state_withholding": 4_000,
    "estimated_payments.federal": 5_000,
}


class TestMigrateTaxEarners:
    def test_joint_moves_the_w2_to_the_spouse(self, tmp_path):
        db = tmp_path / "money.db"
        _seed_legacy_tax(db, {"filing_status": "mfj", **_LEGACY_W2})
        assert config_store.migrate_tax_earners(db) is True

        settings = _settings(db)
        assert not any(key.startswith("w2.") for key in settings)
        assert settings["spouse.w2.income"] == 90_000
        assert settings["spouse.w2.federal_withholding"] == 12_000
        assert settings["spouse.w2.state_withholding"] == 4_000
        assert settings["estimated_payments.federal"] == 5_000
        cfg = config_store.load_tax(db)
        assert cfg.you == EarnerInputs()
        assert cfg.spouse == EarnerInputs(
            wages=90_000, federal_withholding=12_000, state_withholding=4_000,
        )

    def test_no_status_is_joint(self, tmp_path):
        db = tmp_path / "money.db"
        _seed_legacy_tax(db, _LEGACY_W2)
        config_store.migrate_tax_earners(db)
        assert config_store.load_tax(db).spouse.wages == 90_000

    @pytest.mark.parametrize("status", ["single", "hoh", "mfs"])
    def test_any_other_status_keeps_it_yours(self, tmp_path, status):
        db = tmp_path / "money.db"
        _seed_legacy_tax(db, {"filing_status": status, **_LEGACY_W2})
        config_store.migrate_tax_earners(db)

        settings = _settings(db)
        assert not any(key.startswith("spouse.") for key in settings)
        cfg = config_store.load_tax(db)
        assert cfg.you == EarnerInputs(
            wages=90_000, federal_withholding=12_000, state_withholding=4_000,
        )
        assert cfg.spouse == EarnerInputs()

    def test_the_saved_inputs_win_per_field(self, tmp_path):
        db = tmp_path / "money.db"
        _seed_legacy_tax(
            db, {"filing_status": "single", **_LEGACY_W2},
            blob={
                "w2_income": 70_000, "w2_federal_withholding": None,
                "state_estimated_paid": 800, "w2_months": 9,
                "method": "safe_harbor",
            },
        )
        config_store.migrate_tax_earners(db)

        cfg = config_store.load_tax(db)
        assert cfg.you == EarnerInputs(
            wages=70_000, federal_withholding=12_000, state_withholding=4_000,
            w2_months=9,
        )
        assert cfg.federal_estimated_paid == 5_000
        assert cfg.state_estimated_paid == 800
        assert _blob_rows(db) == 0

    def test_saved_inputs_alone_on_a_joint_return(self, tmp_path):
        db = tmp_path / "money.db"
        _seed_legacy_tax(db, {}, blob={"w2_income": 50_000, "w2_months": 6})
        config_store.migrate_tax_earners(db)
        cfg = config_store.load_tax(db)
        assert cfg.spouse == EarnerInputs(wages=50_000, w2_months=6)
        assert cfg.you == EarnerInputs()

    def test_nothing_to_move_writes_only_the_marker(self, tmp_path):
        db = tmp_path / "money.db"
        _seed_legacy_tax(db, {"filing_status": "mfj", "tax_year": 2026})
        assert config_store.migrate_tax_earners(db) is True
        assert _settings(db) == {"filing_status": "mfj", "tax_year": 2026}
        assert config_store.get_meta(db, "tax_earners_migrated_v1")

    def test_an_unreadable_blob_is_skipped_with_one_warning(self, tmp_path, caplog):
        import logging

        db = tmp_path / "money.db"
        _seed_legacy_tax(db, {"filing_status": "single", **_LEGACY_W2}, blob="{not json")
        with caplog.at_level(logging.WARNING, logger="istota.money.config_store"):
            config_store.migrate_tax_earners(db)

        assert config_store.load_tax(db).you.wages == 90_000
        assert _blob_rows(db) == 0
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert str(db) in warnings[0]
        assert "not json" not in warnings[0]

    @pytest.mark.parametrize("saved, stored", [(0, 1), (-3, 1), (6.6, 7), (13, 12)])
    def test_an_unchecked_saved_months_is_brought_into_range(self, tmp_path, saved, stored):
        # The old page stored months unchecked and the projection used them;
        # 0 and 1, or 13 and 12, project the same.
        db = tmp_path / "money.db"
        _seed_legacy_tax(
            db, {"filing_status": "single", **_LEGACY_W2}, blob={"w2_months": saved},
        )
        config_store.migrate_tax_earners(db)
        assert config_store.load_tax(db).you.w2_months == stored

    def test_an_unusable_saved_value_falls_back_to_the_setting(self, tmp_path):
        db = tmp_path / "money.db"
        _seed_legacy_tax(
            db, {"filing_status": "single", **_LEGACY_W2},
            blob={"w2_income": "lots", "w2_months": 40},
        )
        config_store.migrate_tax_earners(db)
        cfg = config_store.load_tax(db)
        assert cfg.you.wages == 90_000
        assert cfg.you.w2_months == 12

    def test_a_second_run_changes_nothing(self, tmp_path):
        db = tmp_path / "money.db"
        _seed_legacy_tax(db, {"filing_status": "mfj", **_LEGACY_W2})
        config_store.migrate_tax_earners(db)
        # The user edits afterwards: their own W-2 now, and a different status.
        config_store.update_tax_inputs(db, you={"wages": 30_000})
        cfg = config_store.load_tax(db)
        cfg.filing_status = "single"
        config_store.save_tax(db, cfg, replace_collections=False)
        before = _settings(db)

        assert config_store.migrate_tax_earners(db) is False
        assert _settings(db) == before

    def test_ensure_initialised_runs_it(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        _seed_legacy_tax(ctx.db_path, {"filing_status": "mfj", **_LEGACY_W2})
        _migrate.ensure_initialised(ctx)
        assert config_store.load_tax(ctx.db_path).spouse.wages == 90_000
        assert config_store.get_meta(ctx.db_path, "tax_earners_migrated_v1")


def _legacy_route_estimate(settings: dict, blob: dict, se_income_ytd: float):
    """The estimate as the route computed it from the one W-2 and the saved inputs.

    Each figure from the saved inputs when present, else the setting; the W-2
    the spouse's on a joint return, yours otherwise; the ledger's SE income
    always yours.
    """
    from istota.money.core.tax import estimate_quarterly_tax

    def val(blob_key, settings_key):
        value = blob.get(blob_key)
        return value if value is not None else settings.get(settings_key, 0)

    status = settings.get("filing_status", "mfj")
    months = blob.get("w2_months", 12)
    w2 = EarnerInputs(
        wages=val("w2_income", "w2.income"),
        federal_withholding=val("w2_federal_withholding", "w2.federal_withholding"),
        state_withholding=val("w2_state_withholding", "w2.state_withholding"),
        w2_months=months,
    )
    if status == "mfj":
        you = EarnerInputs(se_income_ytd=se_income_ytd, w2_months=months)
        spouse = w2
    else:
        you = replace(w2, se_income_ytd=se_income_ytd)
        spouse = None
    return estimate_quarterly_tax(
        you=you, spouse=spouse,
        federal_estimated_paid=val("federal_estimated_paid", "estimated_payments.federal"),
        state_estimated_paid=val("state_estimated_paid", "estimated_payments.state"),
        filing_status=status, tax_year=2026, prior_year_federal_tax=30_000,
        enable_qbi=True, current_quarter=3, income_months=8, state="CA",
    )


def _migrated_estimate(db: Path, se_income_ytd: float):
    from istota.money.core.tax import estimate_quarterly_tax

    cfg = config_store.load_tax(db)
    return estimate_quarterly_tax(
        you=replace(cfg.you, se_income_ytd=se_income_ytd),
        spouse=cfg.spouse if cfg.filing_status == "mfj" else None,
        federal_estimated_paid=cfg.federal_estimated_paid,
        state_estimated_paid=cfg.state_estimated_paid,
        filing_status=cfg.filing_status, tax_year=2026, prior_year_federal_tax=30_000,
        enable_qbi=True, current_quarter=3, income_months=8, state="CA",
    )


def _figures(result) -> dict:
    out = asdict(result)
    # The old route stamped the W-2's months on you as well as the spouse on a
    # joint return; with no wages on you they project nothing.
    for block in out["earners"].values():
        if block is not None and block["wages_annualized"] == 0:
            block.pop("w2_months", None)
    return out


class TestMigratedEstimateEqualsLegacy:
    """A migrated config produces the estimate the old route gave."""

    @pytest.mark.parametrize("status", ["mfj", "single"])
    def test_same_estimate(self, tmp_path, status):
        db = tmp_path / "money.db"
        settings = {"filing_status": status, "tax_year": 2026, **_LEGACY_W2}
        blob = {
            "w2_income": 60_000, "w2_state_withholding": 3_000,
            "state_estimated_paid": 1_000, "w2_months": 10,
        }
        _seed_legacy_tax(db, settings, blob=blob)
        legacy = _legacy_route_estimate(settings, blob, se_income_ytd=48_000)

        config_store.migrate_tax_earners(db)

        migrated = _migrated_estimate(db, se_income_ytd=48_000)
        assert legacy.federal_total_liability > 0
        assert _figures(migrated) == _figures(legacy)
