"""Tests for money.cli module.

The standalone config loader (``load_context`` / ``_parse_user_context`` /
``--config``) was removed: the money CLI is injection-only now. Callers (the
``istota money …`` operator CLI and the money skill) resolve a per-user
:class:`Context` and pass it via ``CliRunner.invoke(obj=...)``; config
(invoicing / monarch / tax) is read only from the per-user money DB through
:mod:`istota.money.config_store`.

These tests therefore build the Context directly and seed any invoicing /
monarch config into the DB.
"""

import json
import threading
import time
from dataclasses import replace
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from istota.money import cli as money_cli
from istota.money import config_store, intake_ops
from istota.money.cli import Context, UserContext, cli, _resolve


@pytest.fixture
def runner():
    return CliRunner()


def _make_context(tmp_path, *, ledgers=None, db_path=None, secrets=None,
                  invoicing_config_path=None, monarch_config_path=None,
                  user="default"):
    """Build an injected Context for a tmp workspace, with the DB initialised."""
    dbp = db_path or (tmp_path / "data" / "money.db")
    dbp.parent.mkdir(parents=True, exist_ok=True)
    config_store.init_db(dbp)
    uctx = UserContext(
        data_dir=tmp_path,
        ledgers=ledgers or [],
        db_path=dbp,
        invoicing_config_path=invoicing_config_path,
        monarch_config_path=monarch_config_path,
    )
    obj = Context()
    obj.users[user] = uctx
    obj.activate_user(user)
    obj.secrets = secrets
    return obj


def _invoke(runner, cli_args, *, tmp_path, ledgers=None, db_path=None,
            secrets=None, invoicing_config_path=None, monarch_config_path=None,
            user="default", obj=None):
    """Invoke a money command through an injected Context."""
    if obj is None:
        obj = _make_context(
            tmp_path, ledgers=ledgers, db_path=db_path, secrets=secrets,
            invoicing_config_path=invoicing_config_path,
            monarch_config_path=monarch_config_path, user=user,
        )
    return runner.invoke(cli, ["-u", user, *cli_args], obj=obj)


def _seed_invoicing(db_path, toml_text):
    """Hydrate the DB invoicing config from a TOML string (old-fixture shape)."""
    cfg = config_store.invoicing_config_from_toml_dict(tomllib.loads(toml_text))
    config_store.save_invoicing(db_path, cfg, replace_collections=True)


def _set_entry(data_dir, index, **columns):
    """Change an entry's stored columns directly, as a hand edit would."""
    from istota.money import db
    from istota.money.work import db_path_for, load_work_entries

    uid = load_work_entries(data_dir)[index].uid
    sets = ", ".join(f"{name} = ?" for name in columns)
    with db.get_db(db_path_for(data_dir)) as conn:
        conn.execute(f"UPDATE work_entries SET {sets} WHERE uid = ?", (*columns.values(), uid))


def _set_invoice(data_dir, number="INV-000001", **columns):
    """Change an invoice's stored columns directly."""
    from istota.money import db
    from istota.money.work import db_path_for

    sets = ", ".join(f"{name} = ?" for name in columns)
    with db.get_db(db_path_for(data_dir)) as conn:
        conn.execute(f"UPDATE invoices SET {sets} WHERE number = ?", (*columns.values(), number))


def _seed_monarch(db_path, toml_text):
    """Hydrate the DB monarch config from a TOML string (old-fixture shape)."""
    cfg = config_store.monarch_config_from_toml_dict(tomllib.loads(toml_text))
    config_store.save_monarch(db_path, cfg, replace_collections=True)


@pytest.fixture
def single_ledger(tmp_path):
    """A default ledger file + the ledgers list for a Context."""
    ledger = tmp_path / "main.beancount"
    ledger.write_text("")
    return ledger, [{"name": "default", "path": ledger}]


@pytest.fixture
def invoicing_ctx(tmp_path):
    """Context (obj) with a seeded invoicing config matching the old fixture.

    Mirrors the previous ``invoicing.toml``: company "Test Co", client "acme"
    (terms 30), services "dev" (hours, 150.0) and "hosting" (flat, 50.0).
    accounting_path "." / invoice_output "invoices" / next_invoice_number 1.
    """
    ledger = tmp_path / "main.beancount"
    ledger.write_text("")
    obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}])
    _seed_invoicing(
        obj.db_path,
        'accounting_path = "."\n'
        'invoice_output = "invoices"\n'
        'next_invoice_number = 1\n\n'
        '[company]\nname = "Test Co"\naddress = "123 Main"\n\n'
        '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
        '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
        'income_account = "Income:Dev"\n\n'
        '[services.hosting]\ndisplay_name = "Hosting"\nrate = 50.0\ntype = "flat"\n'
        'income_account = "Income:Hosting"\n',
    )
    return obj


class TestResolve:
    def test_relative(self, tmp_path):
        assert _resolve(tmp_path, "foo/bar.txt") == tmp_path / "foo/bar.txt"

    def test_absolute(self, tmp_path):
        assert _resolve(tmp_path, "/absolute/path") == Path("/absolute/path")


class TestWorkCommands:
    def test_work_add_and_list(self, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        obj = _make_context(tmp_path, ledgers=ledgers)
        result = _invoke(runner, ["work", "add",
            "-d", "2026-03-01", "-c", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["id"] == 1

        result = _invoke(runner, ["work", "list"], tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert output["count"] == 1
        assert output["entries"][0]["client"] == "acme"
        assert output["entries"][0]["qty"] == 8

    def test_work_list_includes_uid(self, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        obj = _make_context(tmp_path, ledgers=ledgers)
        _invoke(runner, ["work", "add",
            "-d", "2026-03-01", "-c", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        result = _invoke(runner, ["work", "list"], tmp_path=tmp_path, obj=obj)
        entry = json.loads(result.output)["entries"][0]
        assert entry["uid"]
        assert len(entry["uid"]) == 32

    def test_work_backfill_ids(self, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        obj = _make_context(tmp_path, ledgers=ledgers)
        work_dir = Path(obj.data_dir) / "invoices" / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "2026.toml").write_text(
            "[[entries]]\ndate = 2026-03-01\nclient = \"acme\"\nservice = \"dev\"\n"
        )

        result = _invoke(runner, ["work", "backfill-ids"], tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0
        assert json.loads(result.output)["stamped"] == 1

        # Idempotent.
        result = _invoke(runner, ["work", "backfill-ids"], tmp_path=tmp_path, obj=obj)
        assert json.loads(result.output)["stamped"] == 0

    def test_work_remove(self, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        obj = _make_context(tmp_path, ledgers=ledgers)
        _invoke(runner, ["work", "add",
            "-d", "2026-03-01", "-c", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        result = _invoke(runner, ["work", "remove", "1"], tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0
        assert "Removed" in json.loads(result.output)["message"]

    def test_work_update(self, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        obj = _make_context(tmp_path, ledgers=ledgers)
        _invoke(runner, ["work", "add",
            "-d", "2026-03-01", "-c", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        result = _invoke(runner, ["work", "update", "1", "-q", "10"],
            tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0

        result = _invoke(runner, ["work", "list"], tmp_path=tmp_path, obj=obj)
        output = json.loads(result.output)
        assert output["entries"][0]["qty"] == 10

    @pytest.mark.parametrize("client, reason", [
        ("acme", "INV-000001 is paid"),
        ("beta", "INV-000001 is acme's"),
    ])
    def test_work_update_refuses_an_invoice_it_cannot_join(
        self, runner, tmp_path, single_ledger, client, reason,
    ):
        """A paid invoice, or another client's, is an error envelope, not a traceback."""
        from istota.money.work import assign_invoice_number, mark_paid

        _, ledgers = single_ledger
        obj = _make_context(tmp_path, ledgers=ledgers)
        _invoke(runner, ["work", "add",
            "-d", "2026-10-01", "-c", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)
        assign_invoice_number(tmp_path, [1], "INV-000001")
        if client == "acme":
            mark_paid(tmp_path, "INV-000001", "2026-11-01")
        _invoke(runner, ["work", "add",
            "-d", "2026-12-01", "-c", client, "-s", "dev", "-q", "4"],
            tmp_path=tmp_path, obj=obj)

        result = _invoke(runner, ["work", "update", "2", "--invoice", "INV-000001"],
            tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 1
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert reason in output["error"]

        result = _invoke(runner, ["work", "list", "--uninvoiced"],
            tmp_path=tmp_path, obj=obj)
        assert json.loads(result.output)["count"] == 1

    def test_work_list_uninvoiced(self, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        obj = _make_context(tmp_path, ledgers=ledgers)
        _invoke(runner, ["work", "add",
            "-d", "2026-03-01", "-c", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)
        _invoke(runner, ["work", "add",
            "-d", "2026-03-02", "-c", "acme", "-s", "dev", "-q", "4"],
            tmp_path=tmp_path, obj=obj)

        result = _invoke(runner, ["work", "list", "--uninvoiced"],
            tmp_path=tmp_path, obj=obj)
        output = json.loads(result.output)
        assert output["count"] == 2

    def test_work_separate_flag_on_add_update_and_list(self, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        obj = _make_context(tmp_path, ledgers=ledgers)
        _invoke(runner, ["work", "add",
            "-d", "2026-03-01", "-c", "acme", "-s", "dev", "-q", "8", "--separate"],
            tmp_path=tmp_path, obj=obj)
        _invoke(runner, ["work", "add",
            "-d", "2026-03-02", "-c", "acme", "-s", "dev", "-q", "4"],
            tmp_path=tmp_path, obj=obj)

        def flags():
            result = _invoke(runner, ["work", "list"], tmp_path=tmp_path, obj=obj)
            return [e["separate"] for e in json.loads(result.output)["entries"]]

        assert flags() == [True, False]

        result = _invoke(runner, ["work", "update", "1", "--no-separate"],
            tmp_path=tmp_path, obj=obj)
        assert json.loads(result.output)["status"] == "ok"
        result = _invoke(runner, ["work", "update", "2", "--separate"],
            tmp_path=tmp_path, obj=obj)
        assert json.loads(result.output)["status"] == "ok"
        assert flags() == [False, True]

        # An update that doesn't name the flag leaves it as it was.
        _invoke(runner, ["work", "update", "2", "-q", "5"], tmp_path=tmp_path, obj=obj)
        assert flags() == [False, True]


class TestInvoiceGenerateEntries:
    """#754: ``invoice generate --entry UID`` bills exactly the entries named."""

    def _add(self, runner, tmp_path, obj, entry_date, description):
        _invoke(runner, ["work", "add", "-d", entry_date, "-c", "acme", "-s", "dev",
                         "-q", "1", "--description", description],
                tmp_path=tmp_path, obj=obj)

    def _uids(self, runner, tmp_path, obj):
        result = _invoke(runner, ["work", "list"], tmp_path=tmp_path, obj=obj)
        return {e["description"]: e["uid"] for e in json.loads(result.output)["entries"]}

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_named_entries_are_billed_and_others_left(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        for when, name in (("2026-03-01", "a"), ("2026-03-02", "b"), ("2026-04-01", "c")):
            self._add(runner, tmp_path, invoicing_ctx, when, name)
        uids = self._uids(runner, tmp_path, invoicing_ctx)

        result = _invoke(runner, [
            "invoice", "generate", "--entry", uids["a"], "--entry", uids["c"],
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        output = json.loads(result.output)
        assert output["status"] == "ok", output
        assert output["invoice_count"] == 1
        assert output["total"] == 300.0
        remaining = _invoke(runner, ["work", "list", "--uninvoiced"],
                            tmp_path=tmp_path, obj=invoicing_ctx)
        assert [e["description"] for e in json.loads(remaining.output)["entries"]] == ["b"]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_an_unknown_entry_is_an_error(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        self._add(runner, tmp_path, invoicing_ctx, "2026-03-01", "a")

        result = _invoke(runner, ["invoice", "generate", "--entry", "missing-uid"],
                         tmp_path=tmp_path, obj=invoicing_ctx)

        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "missing-uid" in output["error"]
        mock_pdf.assert_not_called()

    def test_period_help_says_it_sweeps_earlier_months(self, runner, tmp_path, invoicing_ctx):
        result = _invoke(runner, ["invoice", "generate", "--help"],
                         tmp_path=tmp_path, obj=invoicing_ctx)
        assert "earlier months included" in " ".join(result.output.split())
        assert "--entry" in result.output


class TestListCommand:
    def test_list_with_config(self, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        result = _invoke(runner, ["list"], tmp_path=tmp_path, ledgers=ledgers)
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["ledger_count"] == 1

    def test_list_no_config(self, runner):
        # No injected Context with users → the group refuses to run.
        result = runner.invoke(cli, ["list"])
        assert result.exit_code == 1


class TestCheckCommand:
    @patch("istota.money.core.ledger.run_bean_check")
    def test_check_success(self, mock_check, runner, tmp_path, single_ledger):
        ledger, ledgers = single_ledger
        ledger.write_text("content")
        mock_check.return_value = (True, [])
        result = _invoke(runner, ["check"], tmp_path=tmp_path, ledgers=ledgers)
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert output["status"] == "ok"


class TestBalancesCommand:
    @patch("istota.money.core.ledger.run_bean_query")
    def test_balances(self, mock_query, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        mock_query.return_value = [{"account": "Assets:Bank", "sum(position)": "1000 USD"}]
        result = _invoke(runner, ["balances"], tmp_path=tmp_path, ledgers=ledgers)
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert output["account_count"] == 1


class TestQueryCommand:
    @patch("istota.money.core.ledger.run_bean_query")
    def test_query(self, mock_query, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        mock_query.return_value = []
        result = _invoke(runner, ["query", "SELECT * LIMIT 1"],
            tmp_path=tmp_path, ledgers=ledgers)
        assert result.exit_code == 0


class TestReportCommand:
    def test_income_statement(self, runner, tmp_path, single_ledger):
        _, ledgers = single_ledger
        result = _invoke(runner, ["report", "income-statement"],
            tmp_path=tmp_path, ledgers=ledgers)
        assert result.exit_code == 0

    def test_balance_sheet_year_through_bean_query(self, runner, tmp_path, single_ledger):
        # ISSUE-1040: the year reached the query only for the income statement.
        ledger, ledgers = single_ledger
        ledger.write_text(
            'option "operating_currency" "USD"\n'
            "2020-01-01 open Assets:Bank USD\n"
            "2020-01-01 open Income:Salary USD\n"
            '2023-03-01 * "Pay"\n'
            "  Assets:Bank      100.00 USD\n"
            "  Income:Salary   -100.00 USD\n"
            '2025-06-01 * "Pay"\n'
            "  Assets:Bank      900.00 USD\n"
            "  Income:Salary   -900.00 USD\n"
        )
        result = _invoke(runner, ["report", "balance-sheet", "--year", "2023"],
            tmp_path=tmp_path, ledgers=ledgers)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["year"] == 2023
        assert [(r["account"], r["sum(position)"].strip()) for r in output["results"]] == [
            ("Assets:Bank", "100.00 USD"),
        ]


class TestWashSalesCommand:
    @patch("istota.money.core.ledger.run_bean_query")
    def test_wash_sales(self, mock_query, runner, tmp_path, single_ledger, monkeypatch):
        # wash-sales is experimental — operator must enable money_wash_sales
        monkeypatch.setenv("ISTOTA_EXPERIMENTAL_FEATURES", "money_wash_sales")
        _, ledgers = single_ledger
        mock_query.return_value = []
        result = _invoke(runner, ["wash-sales"], tmp_path=tmp_path, ledgers=ledgers)
        assert result.exit_code == 0


class TestInvoiceCreate:
    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_service_creates_db_entries(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        result = _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "8",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["invoice_number"] == "INV-000001"
        assert output["total"] == 1200.0

        # Verify work entries exist in DB with invoice number assigned
        result = _invoke(runner, ["work", "list", "--invoiced"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["count"] == 1
        entry = output["entries"][0]
        assert entry["client"] == "acme"
        assert entry["service"] == "dev"
        assert entry["qty"] == 8
        assert entry["invoice"] == "INV-000001"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_manual_item_creates_db_entries(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        result = _invoke(runner, [
            "invoice", "create", "acme", "--item", '"Custom work" 500',
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["total"] == 500.0

        result = _invoke(runner, ["work", "list", "--invoiced"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["count"] == 1
        entry = output["entries"][0]
        assert entry["service"] == "_manual"
        assert entry["amount"] == 500.0
        assert entry["invoice"] == "INV-000001"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_mixed_service_and_manual(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        result = _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "4",
            "--item", '"Travel expenses" 200',
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["total"] == 800.0  # 4 * 150 + 200

        result = _invoke(runner, ["work", "list", "--invoiced"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["count"] == 2

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_visible_in_invoice_list(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "8",
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        result = _invoke(runner, ["invoice", "list"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["invoice_count"] == 1
        assert output["invoices"][0]["invoice_number"] == "INV-000001"
        assert output["invoices"][0]["total"] == 1200.0
        assert output["invoices"][0]["status"] == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_increments_invoice_number(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        _invoke(runner, [
            "invoice", "create", "acme", "-s", "hosting",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        # The counter is now DB-backed (persist_next_invoice_number writes to
        # the DB when invoicing data exists there), not the old TOML file.
        assert config_store.load_invoicing(invoicing_ctx.db_path).next_invoice_number == 2

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_tax_refusal_exits_1_with_its_code(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        from datetime import date

        from istota.money import config_store

        cfg = config_store.load_invoicing(invoicing_ctx.db_path)
        entity = cfg.companies[cfg.default_entity]
        # Fabricated, checksum-valid NIP; a consumer abroad needs a treatment.
        entity.jurisdiction, entity.tax_id, entity.vat_status = "PL", "5260000005", "exempt_subjective"
        entity.currency = "PLN"
        cfg.clients["acme"].country, cfg.clients["acme"].is_business = "CH", False
        config_store.save_invoicing(invoicing_ctx.db_path, cfg)

        for args in (["invoice", "create", "acme", "-s", "dev", "-q", "1"],
                     ["invoice", "generate"]):
            if args[1] == "generate":
                added = _invoke(runner, [
                    "work", "add", "-d", date.today().isoformat(), "-c", "acme", "-s", "dev",
                    "-q", "1",
                ], tmp_path=tmp_path, obj=invoicing_ctx)
                assert added.exit_code == 0, added.output
            result = _invoke(runner, args, tmp_path=tmp_path, obj=invoicing_ctx)
            assert result.exit_code == 1, result.output
            output = json.loads(result.output)
            assert output["code"] == "consumer_abroad"
            assert "consumer services abroad" in output["error"]
        mock_pdf.assert_not_called()

        preview = _invoke(runner, ["invoice", "generate", "--dry-run"],
                          tmp_path=tmp_path, obj=invoicing_ctx)
        assert preview.exit_code == 0, preview.output
        output = json.loads(preview.output)
        assert output["status"] == "ok"
        assert output["invoices"] == []
        [refusal] = output["refused"]
        assert (refusal["client"], refusal["error"]) == ("Acme Corp", "consumer_abroad")
        assert "consumer services abroad" in refusal["detail"]
        mock_pdf.assert_not_called()

    @staticmethod
    def _polish(invoicing_ctx):
        from istota.money import config_store

        cfg = config_store.load_invoicing(invoicing_ctx.db_path)
        entity = cfg.companies[cfg.default_entity]
        # Fabricated, checksum-valid NIPs.
        entity.jurisdiction, entity.tax_id, entity.vat_status = "PL", "5260000005", "exempt_subjective"
        entity.currency = "PLN"
        cfg.clients["acme"].country, cfg.clients["acme"].tax_id = "PL", "1234563218"
        config_store.save_invoicing(invoicing_ctx.db_path, cfg)

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_manual_item_carries_its_polish_line_fields(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        from istota.money.work import get_invoice

        self._polish(invoicing_ctx)
        result = _invoke(runner, [
            "invoice", "create", "acme",
            "--item", '"Licence  fee" 300 unit=szt. pkwiu=58.29 ryczalt_rate=8.5',
            "--item", '"Travel" 40',
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        assert result.exit_code == 0, result.output
        number = json.loads(result.output)["invoice_number"]
        lines = get_invoice(tmp_path, number).tax["lines"]
        assert [(line["description"], line["unit"], line["pkwiu"], line["ryczalt_rate"])
                for line in lines] == [
            ("Licence  fee", "szt.", "58.29", "8.5"),
            ("Travel", "szt.", "", ""),
        ]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_manual_item_charges_its_own_vat_rate(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        from istota.money import config_store
        from istota.money.work import get_invoice

        self._polish(invoicing_ctx)
        cfg = config_store.load_invoicing(invoicing_ctx.db_path)
        cfg.companies[cfg.default_entity].vat_status = "registered"
        config_store.save_invoicing(invoicing_ctx.db_path, cfg)
        result = _invoke(runner, [
            "invoice", "create", "acme",
            "--item", '"Szkolenie" 1000 vat_rate=8',
            "--item", '"Licencja" 100',
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        assert result.exit_code == 0, result.output
        tax = get_invoice(tmp_path, json.loads(result.output)["invoice_number"]).tax
        assert [line["rate_code"] for line in tax["lines"]] == ["8", "23"]
        assert tax["gross_total"] == "1203.00"

    @pytest.mark.parametrize("item, message", [
        ('"Licence" 300 pkwiu=62-02', "Not a PKWiU code"),
        ('"Licence" 300 ryczalt_rate=11', "Not a ryczałt rate"),
        ('"Licence" 300 vat_rate=7', "Not a VAT rate"),
        ('"Licence" 300 unit=' + "x" * 17, "unit is at most"),
        ('"Licence" 300 vat=23', "Unknown item field 'vat'"),
        ('"Licence" 300 unit=h unit=d', "given twice"),
        ("unit=h", "Invalid item format"),
    ])
    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_bad_item_field_is_refused(
        self, mock_pdf, runner, tmp_path, invoicing_ctx, item, message,
    ):
        self._polish(invoicing_ctx)
        result = _invoke(runner, ["invoice", "create", "acme", "--item", item],
                         tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert message in output["error"]
        mock_pdf.assert_not_called()

    def test_unknown_client_error(self, runner, tmp_path, invoicing_ctx):
        result = _invoke(runner, [
            "invoice", "create", "nonexistent", "-s", "dev", "-q", "1",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "nonexistent" in output["error"]

    def test_unknown_service_error(self, runner, tmp_path, invoicing_ctx):
        result = _invoke(runner, [
            "invoice", "create", "acme", "-s", "nonexistent", "-q", "1",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "nonexistent" in output["error"]

    def test_no_items_error(self, runner, tmp_path, invoicing_ctx):
        result = _invoke(runner, [
            "invoice", "create", "acme",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "No line items" in output["error"]


class TestInvoiceGenerateScheduleState:
    @staticmethod
    def _generate_previous_month(
        runner, tmp_path, invoicing_ctx, *, dry_run=False,
    ):
        from datetime import date, timedelta
        from istota.money.db import init_db

        config = config_store.load_invoicing(invoicing_ctx.db_path)
        config.clients["acme"].schedule = "monthly"
        config.clients["acme"].schedule_day = 1
        config_store.save_invoicing(invoicing_ctx.db_path, config)
        init_db(invoicing_ctx.db_path)

        this_month = date.today().replace(day=1)
        previous_month = (this_month - timedelta(days=1)).replace(day=1)
        for entry_date in (previous_month, this_month):
            _invoke(runner, [
                "work", "add", "-d", entry_date.isoformat(),
                "-c", "acme", "-s", "dev", "-q", "8",
            ], tmp_path=tmp_path, obj=invoicing_ctx)

        args = [
            "invoice", "generate", "--period", previous_month.strftime("%Y-%m"),
        ]
        if dry_run:
            args.append("--dry-run")
        return _invoke(runner, args, tmp_path=tmp_path, obj=invoicing_ctx)

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_manual_generation_prevents_a_scheduled_invoice_for_the_remainder(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        from istota.money.db import get_db, get_invoice_schedule_state

        result = self._generate_previous_month(runner, tmp_path, invoicing_ctx)

        assert result.exit_code == 0, result.output
        assert "client_key" not in json.loads(result.output)["invoices"][0]
        with get_db(invoicing_ctx.db_path) as conn:
            state = get_invoice_schedule_state(conn, "acme")
        assert state is not None
        assert state.last_generation_at is not None

        scheduled = _invoke(
            runner, ["run-scheduled"], tmp_path=tmp_path, obj=invoicing_ctx,
        )
        assert scheduled.exit_code == 0, scheduled.output
        assert json.loads(scheduled.output)["message"] == "No scheduled invoices due"

        remaining = _invoke(
            runner, ["work", "list", "--uninvoiced"],
            tmp_path=tmp_path, obj=invoicing_ctx,
        )
        assert json.loads(remaining.output)["count"] == 1

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_invoice_history_guards_against_missing_schedule_state(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        from istota.money.db import get_db

        result = self._generate_previous_month(runner, tmp_path, invoicing_ctx)
        assert result.exit_code == 0, result.output
        with get_db(invoicing_ctx.db_path) as conn:
            conn.execute(
                "DELETE FROM invoice_schedule_state WHERE client_key = ?", ("acme",),
            )

        scheduled = _invoke(
            runner, ["run-scheduled"], tmp_path=tmp_path, obj=invoicing_ctx,
        )

        assert scheduled.exit_code == 0, scheduled.output
        assert json.loads(scheduled.output)["message"] == "No scheduled invoices due"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_scheduled_result_keeps_the_client_key(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        from datetime import date
        from istota.money.db import init_db

        config = config_store.load_invoicing(invoicing_ctx.db_path)
        config.clients["acme"].schedule = "monthly"
        config.clients["acme"].schedule_day = 1
        config_store.save_invoicing(invoicing_ctx.db_path, config)
        init_db(invoicing_ctx.db_path)
        _invoke(runner, [
            "work", "add", "-d", date.today().isoformat(),
            "-c", "acme", "-s", "dev", "-q", "8",
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        result = _invoke(
            runner, ["run-scheduled"], tmp_path=tmp_path, obj=invoicing_ctx,
        )

        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["invoice_count"] == 1
        assert output["invoices"][0]["client_key"] == "acme"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_dry_run_does_not_record_the_client_schedule(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        from istota.money.db import get_db, get_invoice_schedule_state

        result = self._generate_previous_month(
            runner, tmp_path, invoicing_ctx, dry_run=True,
        )

        assert result.exit_code == 0, result.output
        with get_db(invoicing_ctx.db_path) as conn:
            state = get_invoice_schedule_state(conn, "acme")
        assert state is None


class TestInvoicePaid:
    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_ledger_posting_false_skips_post(self, mock_pdf, runner, tmp_path):
        """When client has ledger_posting = false, invoice paid skips ledger entry."""
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}])
        _seed_invoicing(
            obj.db_path,
            'accounting_path = "."\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "Test Co"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[clients.acme.invoicing]\nledger_posting = false\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
            'income_account = "Income:Dev"\n',
        )

        # Create an invoice
        _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "8",
        ], tmp_path=tmp_path, obj=obj)

        # Record payment — should NOT write to ledger
        result = _invoke(runner, [
            "invoice", "paid", "INV-000001", "-d", "2026-04-15",
        ], tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["no_post"] is True

        # Ledger should remain empty
        assert ledger.read_text() == ""

        # Invoice should be marked paid
        result = _invoke(runner, ["invoice", "list", "--all"],
            tmp_path=tmp_path, obj=obj)
        output = json.loads(result.output)
        assert output["invoices"][0]["status"] == "paid"


class TestInvoicePaidWithAMixedCaseEntryClient:
    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_an_imported_acme_entry_can_be_paid(self, mock_pdf, runner, tmp_path):
        """ISSUE-1026: the paid path looked the entry's client up exactly and
        refused an invoice whose entries came from the legacy import as `Acme`."""
        from istota.money.db import get_db

        obj = _make_context(tmp_path)
        _seed_invoicing(
            obj.db_path,
            'accounting_path = "."\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "Test Co"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[clients.acme.invoicing]\nledger_posting = false\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
            'income_account = "Income:Dev"\n',
        )
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
                tmp_path=tmp_path, obj=obj)
        with get_db(obj.db_path) as conn:
            conn.execute("UPDATE work_entries SET client = 'Acme'")
            conn.commit()

        result = _invoke(runner, ["invoice", "paid", "INV-000001", "-d", "2026-04-15"],
                         tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["status"] == "ok"


class TestInvoicePaidPostsTheIssuedAmounts:
    """A payment books exactly what the invoice billed, split as it was issued."""

    def _ledger(self, invoicing_ctx):
        ledger = invoicing_ctx.ledgers[0]["path"]
        ledger.write_text(
            'option "operating_currency" "USD"\n'
            "2020-01-01 open Assets:Bank:Checking\n"
            "2020-01-01 open Income:Dev\n"
            "2020-01-01 open Income:Hosting\n"
            "2020-01-01 open Income:Services\n"
        )
        return ledger

    def _pay(self, runner, tmp_path, obj):
        result = _invoke(runner, [
            "invoice", "paid", "INV-000001", "-d", "2026-04-15", "-b", "Assets:Bank:Checking",
        ], tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_rate_change_after_issue_changes_nothing(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        ledger = self._ledger(invoicing_ctx)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        _seed_invoicing(
            invoicing_ctx.db_path,
            'accounting_path = "."\ninvoice_output = "invoices"\n\n'
            '[company]\nname = "Test Co"\n\n[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 200.0\ntype = "hours"\n'
            'income_account = "Income:Dev"\n',
        )

        out = self._pay(runner, tmp_path, invoicing_ctx)

        assert out["status"] == "ok", out
        assert out["amount"] == 1200.0
        text = ledger.read_text()
        assert "Assets:Bank:Checking  1200.00 USD" in text
        assert "Income:Dev  -1200.00 USD" in text

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_manual_only_invoice_can_be_paid(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        ledger = self._ledger(invoicing_ctx)
        _invoke(runner, ["invoice", "create", "acme", "--item", '"Custom work" 500'],
            tmp_path=tmp_path, obj=invoicing_ctx)

        out = self._pay(runner, tmp_path, invoicing_ctx)

        assert out["status"] == "ok", out
        assert out["amount"] == 500.0
        assert "Income:Services  -500.00 USD" in ledger.read_text()

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_mixed_invoice_posts_its_whole_total(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        ledger = self._ledger(invoicing_ctx)
        _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "2", "--item", '"Travel" 300',
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        out = self._pay(runner, tmp_path, invoicing_ctx)

        assert out["status"] == "ok", out
        assert out["amount"] == 600.0
        text = ledger.read_text()
        assert "Assets:Bank:Checking  600.00 USD" in text
        assert "Income:Dev  -300.00 USD" in text
        assert "Income:Services  -300.00 USD" in text

    def _seed_currency(self, invoicing_ctx, line):
        _seed_invoicing(
            invoicing_ctx.db_path,
            'accounting_path = "."\ninvoice_output = "invoices"\n\n'
            f'[company]\nname = "Test Co"\n{line}\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
            'income_account = "Income:Dev"\n',
        )

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_currency_change_after_issue_changes_nothing(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        ledger = self._ledger(invoicing_ctx)
        self._seed_currency(invoicing_ctx, 'currency = "EUR"')
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        self._seed_currency(invoicing_ctx, 'currency = "USD"')

        out = self._pay(runner, tmp_path, invoicing_ctx)

        assert out["status"] == "ok", out
        text = ledger.read_text()
        assert "Assets:Bank:Checking  1200.00 EUR" in text
        assert "Income:Dev  -1200.00 EUR" in text

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_an_invoice_from_before_the_column_books_the_entity_currency(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        from istota.money.db import get_db

        ledger = self._ledger(invoicing_ctx)
        self._seed_currency(invoicing_ctx, 'currency = "EUR"')
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        with get_db(invoicing_ctx.db_path) as conn:
            conn.execute("UPDATE invoices SET currency = ''")
        self._seed_currency(invoicing_ctx, 'currency = "CHF"')

        out = self._pay(runner, tmp_path, invoicing_ctx)

        assert out["status"] == "ok", out
        assert "Assets:Bank:Checking  1200.00 CHF" in ledger.read_text()

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_vat_invoice_books_income_net_and_the_vat_to_its_account(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        """ISSUE-1341: the bank takes the gross, income the net, the VAT account the VAT."""
        ledger = invoicing_ctx.ledgers[0]["path"]
        ledger.write_text(
            'option "operating_currency" "PLN"\n'
            "2020-01-01 open Assets:Bank:Checking\n"
            "2020-01-01 open Income:Dev\n"
            "2020-01-01 open Liabilities:VAT:Payable\n"
        )
        _seed_invoicing(
            invoicing_ctx.db_path,
            'accounting_path = "."\ninvoice_output = "invoices"\nnext_invoice_number = 1\n\n'
            '[company]\nname = "Test Co"\ncurrency = "PLN"\njurisdiction = "PL"\n'
            'tax_id = "5260000005"\nvat_status = "registered"\n\n'
            '[clients.acme]\nname = "Acme Sp. z o.o."\nterms = 30\ncountry = "PL"\n'
            'tax_id = "1234563218"\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
            'income_account = "Income:Dev"\n',
        )
        created = _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
                          tmp_path=tmp_path, obj=invoicing_ctx)
        assert created.exit_code == 0, created.output

        out = self._pay(runner, tmp_path, invoicing_ctx)

        assert out["status"] == "ok", out
        assert out["amount"] == 1476.0
        text = ledger.read_text()
        assert "Assets:Bank:Checking  1476.00 PLN" in text
        assert "Income:Dev  -1200.00 PLN" in text
        assert "Liabilities:VAT:Payable  -276.00 PLN" in text


class TestInvoicePaidRollsBackAFailedCheck:
    """A payment whose ledger fails bean-check is not booked (ISSUE-1025)."""

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_retry_after_fixing_the_ledger_books_one_payment(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        ledger = invoicing_ctx.ledgers[0]["path"]
        before = (
            'option "operating_currency" "USD"\n'
            "2024-01-01 open Assets:Bank:Checking\n"
        )
        ledger.write_text(before)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=invoicing_ctx)

        first = json.loads(_invoke(runner, [
            "invoice", "paid", "INV-000001", "-d", "2026-12-01",
        ], tmp_path=tmp_path, obj=invoicing_ctx).output)

        assert first["status"] == "error"
        assert first["validation_errors"]
        assert ledger.read_text() == before
        listed = json.loads(_invoke(runner, ["invoice", "list", "--all"],
            tmp_path=tmp_path, obj=invoicing_ctx).output)
        assert listed["invoices"][0]["status"] == "outstanding"

        ledger.write_text(before + "2024-01-01 open Income:Dev\n")
        second = json.loads(_invoke(runner, [
            "invoice", "paid", "INV-000001", "-d", "2026-12-01",
        ], tmp_path=tmp_path, obj=invoicing_ctx).output)

        assert second["status"] == "ok", second
        assert ledger.read_text().count('"Payment for INV-000001"') == 1

    def _valid_ledger(self, invoicing_ctx):
        ledger = invoicing_ctx.ledgers[0]["path"]
        ledger.write_text(
            'option "operating_currency" "USD"\n'
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Income:Dev\n"
        )
        return ledger

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_failed_mark_paid_books_nothing(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        import sqlite3

        from istota.money import work

        ledger = self._valid_ledger(invoicing_ctx)
        before = ledger.read_text()
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=invoicing_ctx)

        with patch.object(
            work, "mark_paid", side_effect=sqlite3.OperationalError("database is locked"),
        ):
            failed = _invoke(runner, [
                "invoice", "paid", "INV-000001", "-d", "2026-12-01",
            ], tmp_path=tmp_path, obj=invoicing_ctx)
        assert failed.exit_code != 0
        assert ledger.read_text() == before

        retry = json.loads(_invoke(runner, [
            "invoice", "paid", "INV-000001", "-d", "2026-12-01",
        ], tmp_path=tmp_path, obj=invoicing_ctx).output)
        assert retry["status"] == "ok", retry
        assert ledger.read_text().count('"Payment for INV-000001"') == 1

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_an_invoice_settled_elsewhere_meanwhile_books_nothing(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        from istota.money import work

        ledger = self._valid_ledger(invoicing_ctx)
        before = ledger.read_text()
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=invoicing_ctx)

        with patch.object(work, "mark_paid", return_value=0):
            out = json.loads(_invoke(runner, [
                "invoice", "paid", "INV-000001", "-d", "2026-12-01",
            ], tmp_path=tmp_path, obj=invoicing_ctx).output)

        assert out["status"] == "error"
        assert ledger.read_text() == before


class TestAddTransactionCommand:
    def test_reports_the_amount_it_booked(self, runner, tmp_path, single_ledger):
        ledger, ledgers = single_ledger
        ledger.write_text(
            'option "operating_currency" "USD"\n'
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food\n"
        )

        result = _invoke(runner, [
            "add-transaction", "-d", "2024-03-01", "-p", "Store", "-n", "Thing",
            "--debit", "Expenses:Food", "--credit", "Assets:Bank:Checking",
            "-a", "2.675",
        ], tmp_path=tmp_path, ledgers=ledgers)

        out = json.loads(result.output)
        assert out["status"] == "ok", out
        assert out["amount"] == 2.68
        assert "  Expenses:Food  2.68 USD\n" in ledger.read_text()


class TestInvoiceUnpaid:
    """The inverse of `invoice paid`, and the way back from a wrong auto-match.

    `invoice void` is not that inverse — it clears the invoice number too,
    un-invoicing the work rather than reopening the invoice.
    """

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_unpaid_reopens_a_paid_invoice(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        _invoke(runner, [
            "invoice", "paid", "INV-000001", "-d", "2026-04-15", "--no-post",
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        result = _invoke(runner, ["invoice", "unpaid", "INV-000001"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["entries_cleared"] == 1

        listed = json.loads(_invoke(runner, ["invoice", "list"],
            tmp_path=tmp_path, obj=invoicing_ctx).output)
        assert listed["invoices"][0]["status"] == "outstanding"
        # The work stays invoiced — only the payment was undone.
        work = json.loads(_invoke(runner, ["work", "list", "--invoiced"],
            tmp_path=tmp_path, obj=invoicing_ctx).output)
        assert work["count"] == 1

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_unpaid_on_an_outstanding_invoice_is_an_error(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=invoicing_ctx)

        result = _invoke(runner, ["invoice", "unpaid", "INV-000001"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "not marked paid" in output["error"]

    def test_unpaid_unknown_invoice_is_an_error(self, runner, tmp_path, invoicing_ctx):
        result = _invoke(runner, ["invoice", "unpaid", "INV-999999"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "not found" in output["error"]


class TestInvoiceVoid:
    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_void_unpaid_invoice(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        # Create an invoice
        _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "8",
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        result = _invoke(runner, ["invoice", "void", "INV-000001"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["entries_voided"] == 1
        assert output["was_paid"] is False

        # Verify entry is now uninvoiced
        result = _invoke(runner, ["work", "list", "--uninvoiced"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["count"] == 1

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_void_paid_invoice_blocked(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "8",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        # Mark paid (skip ledger posting since no real ledger)
        _invoke(runner, [
            "invoice", "paid", "INV-000001", "-d", "2026-04-15", "--no-post",
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        result = _invoke(runner, ["invoice", "void", "INV-000001"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "paid" in output["error"].lower()

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_void_paid_invoice_with_force(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "8",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        _invoke(runner, [
            "invoice", "paid", "INV-000001", "-d", "2026-04-15", "--no-post",
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        result = _invoke(runner, [
            "invoice", "void", "INV-000001", "--force",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["entries_voided"] == 1
        assert output["was_paid"] is True

    def test_void_nonexistent_invoice(self, runner, tmp_path, invoicing_ctx):
        result = _invoke(runner, ["invoice", "void", "INV-999999"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "not found" in output["error"].lower()

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_void_then_reinvoice(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        # Create and void
        _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "8",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        _invoke(runner, ["invoice", "void", "INV-000001"],
            tmp_path=tmp_path, obj=invoicing_ctx)

        # Entry should be uninvoiced and available for re-invoicing
        result = _invoke(runner, ["work", "list", "--uninvoiced"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["count"] == 1

        # Invoice number counter was already bumped to 2, so next invoice is INV-000002
        result = _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "8",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["invoice_number"] == "INV-000002"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_void_with_delete_pdf(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        _invoke(runner, [
            "invoice", "create", "acme", "-s", "dev", "-q", "8",
        ], tmp_path=tmp_path, obj=invoicing_ctx)

        # --delete-pdf should not crash (was broken: 2-tuple vs 3-tuple unpack)
        result = _invoke(runner, [
            "invoice", "void", "INV-000001", "--delete-pdf",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["entries_voided"] == 1


class TestInvoiceVoidRecord:
    """#755: a void keeps its record, with a reason and replacements."""

    @staticmethod
    def _fake_pdf(html, output_path, **kwargs):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"%PDF-1.4")

    def _create(self, runner, tmp_path, ctx, qty="8"):
        result = _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", qty],
            tmp_path=tmp_path, obj=ctx)
        return json.loads(result.output)

    def test_reason_and_replacements_are_recorded_and_listed(self, runner, tmp_path, invoicing_ctx):
        with patch("istota.money.core.invoicing.generate_invoice_pdf", self._fake_pdf):
            first = self._create(runner, tmp_path, invoicing_ctx)
            self._create(runner, tmp_path, invoicing_ctx, qty="4")
            self._create(runner, tmp_path, invoicing_ctx, qty="2")

        result = _invoke(runner, [
            "invoice", "void", "INV-000001", "--reason", "two jobs on one invoice",
            "--replaced-by", "INV-000002,INV-000003",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "ok", output
        assert output["void_reason"] == "two jobs on one invoice"
        assert output["replaced_by"] == ["INV-000002", "INV-000003"]

        original = Path(first["file"])
        renamed = original.with_name(f"{original.stem}-VOID.pdf")
        assert not original.exists() and renamed.exists()
        assert output["pdf_path"] == str(renamed)

        listed = json.loads(_invoke(runner, ["invoice", "list"],
            tmp_path=tmp_path, obj=invoicing_ctx).output)
        rows = {row["invoice_number"]: row for row in listed["invoices"]}
        voided = rows["INV-000001"]
        assert voided["status"] == "voided"
        assert voided["voided_at"]
        assert voided["void_reason"] == "two jobs on one invoice"
        assert voided["replaced_by"] == ["INV-000002", "INV-000003"]
        assert voided["total"] == 1200.0
        assert listed["invoice_count"] == 3
        assert listed["outstanding_count"] == 2

        active = json.loads(_invoke(runner, ["invoice", "list", "--active"],
            tmp_path=tmp_path, obj=invoicing_ctx).output)
        assert [row["invoice_number"] for row in active["invoices"]] == ["INV-000002", "INV-000003"]
        assert active["outstanding_count"] == 2

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_an_unknown_replacement_is_an_error(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        self._create(runner, tmp_path, invoicing_ctx)
        result = _invoke(runner, ["invoice", "void", "INV-000001", "--replaced-by", "INV-000009"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "INV-000009" in output["error"]
        listed = json.loads(_invoke(runner, ["invoice", "list"],
            tmp_path=tmp_path, obj=invoicing_ctx).output)
        assert listed["invoices"][0]["status"] == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_voiding_twice_says_when(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        self._create(runner, tmp_path, invoicing_ctx)
        voided = json.loads(_invoke(runner, ["invoice", "void", "INV-000001"],
            tmp_path=tmp_path, obj=invoicing_ctx).output)
        result = _invoke(runner, ["invoice", "void", "INV-000001"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        # The stored stamp is UTC; the local date differs from it near midnight.
        assert output["error"].endswith(f"already voided on {voided['voided_at'][:10]}")

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_paid_voided_invoice_reports_it_was_paid(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        self._create(runner, tmp_path, invoicing_ctx)
        _invoke(runner, ["invoice", "paid", "INV-000001", "-d", "2026-04-15", "--no-post"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        _invoke(runner, ["invoice", "void", "INV-000001", "--force"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        listed = json.loads(_invoke(runner, ["invoice", "list"],
            tmp_path=tmp_path, obj=invoicing_ctx).output)
        (row,) = listed["invoices"]
        assert row["status"] == "voided"
        assert row["was_paid"] is True
        assert "paid_date" not in row
        assert listed["outstanding_count"] == 0

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_manual_invoice_lists_its_stored_total(self, mock_pdf, runner, tmp_path, invoicing_ctx):
        _invoke(runner, ["invoice", "create", "acme", "--item", '"Custom work" 500'],
            tmp_path=tmp_path, obj=invoicing_ctx)
        listed = json.loads(_invoke(runner, ["invoice", "list"],
            tmp_path=tmp_path, obj=invoicing_ctx).output)
        assert listed["invoices"][0]["total"] == 500.0


class TestInvoiceListDate:
    """ISSUE-256: `invoice list` reports the invoice's date, not its first work."""

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_reports_the_issue_date_not_the_earliest_work(
        self, mock_pdf, runner, tmp_path, invoicing_ctx,
    ):
        from datetime import date as _date

        for when in ("2026-01-05", "2026-01-20"):
            _invoke(runner, [
                "work", "add", "--date", when, "--client", "acme",
                "--service", "dev", "--qty", "4",
            ], tmp_path=tmp_path, obj=invoicing_ctx)
        _invoke(runner, ["invoice", "generate", "--period", "2026-01"],
            tmp_path=tmp_path, obj=invoicing_ctx)

        result = _invoke(runner, ["invoice", "list"],
            tmp_path=tmp_path, obj=invoicing_ctx)
        invoice = json.loads(result.output)["invoices"][0]
        assert invoice["date"] == _date.today().isoformat()


class TestSyncMonarchProfiles:
    def test_sync_no_ledger_calls_sync_all_profiles(self, runner, tmp_path):
        """sync-monarch without --ledger calls sync_all_profiles."""
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}])
        _seed_monarch(
            obj.db_path,
            '[monarch]\nsession_id = "sid"\ncsrftoken = "csrf"\n\n'
            '[monarch.sync]\nlookback_days = 30\n\n'
            '[monarch.profiles.default]\nledger = "default"\n',
        )

        with patch("istota.money.core.transactions.sync_all_profiles") as mock_sync:
            mock_sync.return_value = {"status": "ok", "message": "test"}
            result = _invoke(runner, ["sync-monarch"], tmp_path=tmp_path, obj=obj)
            assert result.exit_code == 0, result.output
            mock_sync.assert_called_once()

    def test_sync_with_ledger_and_profiles(self, runner, tmp_path):
        """sync-monarch --ledger syncs only matching profile."""
        biz_ledger = tmp_path / "biz.beancount"
        biz_ledger.write_text("")
        obj = _make_context(tmp_path, ledgers=[{"name": "biz", "path": biz_ledger}])
        _seed_monarch(
            obj.db_path,
            '[monarch]\nsession_id = "sid"\ncsrftoken = "csrf"\n\n'
            '[monarch.sync]\nlookback_days = 30\n\n'
            '[monarch.profiles.business]\n'
            'ledger = "biz"\n\n'
            '[monarch.profiles.business.tags]\n'
            'include = ["business"]\n',
        )

        with patch("istota.money.core.transactions.fetch_monarch_transactions") as mock_fetch:
            mock_fetch.return_value = []
            with patch("istota.money.core.transactions.sync_monarch") as mock_sync:
                mock_sync.return_value = {"status": "ok", "transaction_count": 0}
                result = _invoke(runner, ["sync-monarch", "-l", "biz"],
                    tmp_path=tmp_path, obj=obj)
                assert result.exit_code == 0, result.output
                mock_sync.assert_called_once()
                call_kwargs = mock_sync.call_args
                assert call_kwargs[1]["profile"] == "business"


class TestInvoicePaidBooksToTheIssuedEntity:
    """ISSUE-1056: a payment books to the entity the invoice was issued under."""

    def _config(self, client_entity):
        return (
            'accounting_path = "."\ninvoice_output = "invoices"\n'
            'next_invoice_number = 1\ndefault_entity = "us"\n'
            '[companies.us]\nname = "US Co"\nbank_account = "Assets:US:Bank"\ncurrency = "USD"\n'
            '[companies.eu]\nname = "EU Co"\nbank_account = "Assets:EU:Bank"\ncurrency = "EUR"\n'
            f'[clients.acme]\nname = "Acme Corp"\nentity = "{client_entity}"\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
            'income_account = "Income:Dev"\n'
        )

    def _issue_then_move_the_client(self, runner, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            'option "operating_currency" "USD"\n'
            "2020-01-01 open Assets:US:Bank\n2020-01-01 open Assets:EU:Bank\n"
            "2020-01-01 open Income:Dev\n"
        )
        obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}])
        _seed_invoicing(obj.db_path, self._config("us"))
        created = _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
                          tmp_path=tmp_path, obj=obj)
        assert created.exit_code == 0, created.output
        _seed_invoicing(obj.db_path, self._config("eu"))
        return obj, ledger

    def _pay(self, runner, tmp_path, obj):
        result = _invoke(runner, ["invoice", "paid", "INV-000001", "-d", "2026-04-15"],
                         tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["status"] == "ok", out
        return out

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_client_entity_change_after_issue_does_not_move_the_payment(
        self, mock_pdf, runner, tmp_path,
    ):
        obj, ledger = self._issue_then_move_the_client(runner, tmp_path)
        self._pay(runner, tmp_path, obj)
        text = ledger.read_text()
        assert "Assets:US:Bank  1200.00 USD" in text
        assert "Assets:EU:Bank" not in text.split("open Income:Dev", 1)[1]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_migrated_row_with_no_entity_resolves_as_before(
        self, mock_pdf, runner, tmp_path,
    ):
        obj, ledger = self._issue_then_move_the_client(runner, tmp_path)
        # The migration stores neither the entity nor the currency.
        _set_invoice(tmp_path, entity="", currency="")
        self._pay(runner, tmp_path, obj)
        assert "Assets:EU:Bank  1200.00 EUR" in ledger.read_text()

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_an_entity_no_longer_configured_is_refused_not_guessed(
        self, mock_pdf, runner, tmp_path,
    ):
        obj, ledger = self._issue_then_move_the_client(runner, tmp_path)
        before = ledger.read_text()
        _set_invoice(tmp_path, entity="gone")
        result = _invoke(runner, ["invoice", "paid", "INV-000001", "-d", "2026-04-15"],
                         tmp_path=tmp_path, obj=obj)
        out = json.loads(result.output)
        assert out["status"] == "error"
        assert "'gone', which is no longer configured" in out["error"]
        assert ledger.read_text() == before
        listed = json.loads(_invoke(runner, ["invoice", "list", "--all"],
                                    tmp_path=tmp_path, obj=obj).output)
        assert listed["invoices"][0]["status"] == "outstanding"


class TestSyncMonarchInvoiceMatching:
    """ISSUE-083: a synced credit settles the one open invoice it fits.

    These go through the real ``sync-monarch`` command with only the Monarch
    fetch stubbed, so they cover the wiring between the core sync's
    ``imported`` list, the matcher, and the work-entry store.
    """

    _MONARCH_TOML = (
        '[monarch]\nsession_id = "sid"\ncsrftoken = "csrf"\n\n'
        '[monarch.sync]\nlookback_days = 30\n\n'
        '[monarch.categories]\nConsulting = "Income:Consulting"\n\n'
        '[monarch.profiles.default]\nledger = "default"\n'
    )

    def _ctx(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text("2024-01-01 open Assets:Bank:Checking\n"
                          "2024-01-01 open Income:Consulting\n"
                          "2024-01-01 open Assets:Bank:Business\n"
                          "2024-01-01 open Liabilities:Card\n")
        obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}])
        _seed_invoicing(
            obj.db_path,
            'accounting_path = "."\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "Test Co"\n'
            'payment_detection_enabled = true\npayment_detection_ledger = "default"\n'
            'payment_detection_income_account = "Income:Consulting"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            # Deliberately left on: with posting disabled, the "no double
            # booking" assertion below would hold no matter what the matcher
            # did, and would prove nothing.
            '[clients.acme.invoicing]\nledger_posting = true\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
            'income_account = "Income:Dev"\n',
        )
        _seed_monarch(obj.db_path, self._MONARCH_TOML)
        return obj

    def _credit(self, amount, payee="Acme Corp", days_after=0, tags=()):
        from datetime import date, timedelta
        return {
            "id": f"mon-{payee}-{amount}-{days_after}",
            "date": (date.today() + timedelta(days=days_after)).isoformat(),
            "merchant": {"name": payee},
            "category": {"name": "Consulting"},
            "account": {"displayName": "Checking"},
            "amount": amount, "notes": "",
            "tags": [{"name": t} for t in tags],
        }

    def _sync(self, runner, tmp_path, obj, txns, extra_args=()):
        with patch("istota.money.core.transactions.fetch_monarch_transactions") as fetch:
            fetch.return_value = txns
            result = _invoke(runner, ["sync-monarch", *extra_args],
                tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    def _invoice_status(self, runner, tmp_path, obj, number="INV-000001"):
        result = _invoke(runner, ["invoice", "list", "--all"],
            tmp_path=tmp_path, obj=obj)
        invoices = json.loads(result.output)["invoices"]
        return next(i for i in invoices if i["invoice_number"] == number)["status"]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_run_that_refuses_a_client_still_matches_what_it_issued(
        self, mock_pdf, runner, tmp_path,
    ):
        """ISSUE-1347: the credit was in the ledger before its invoice was issued."""
        from datetime import date

        obj = self._ctx(tmp_path)
        cfg = config_store.load_invoicing(obj.db_path)
        cfg.companies["jdg"] = replace(
            cfg.company, key="jdg", name="JDG", jurisdiction="PL", tax_id="5260000005",
            payment_detection_enabled=False,
        )
        cfg.clients["beta"] = replace(
            cfg.clients["acme"], key="beta", name="Beta GmbH", entity="jdg", country="DE",
        )
        config_store.save_invoicing(obj.db_path, cfg)
        today = date.today().isoformat()
        ledger = tmp_path / "main.beancount"
        ledger.write_text(ledger.read_text() + (
            f'\n{today} * "Acme Corp" "Consulting"\n  id: "credit-1"\n'
            "  Assets:Bank:Checking  1200.00 USD\n  Income:Consulting\n"
        ))
        for client in ("acme", "beta"):
            added = _invoke(runner, ["work", "add", "-d", today, "-c", client, "-s", "dev",
                                     "-q", "8"], tmp_path=tmp_path, obj=obj)
            assert added.exit_code == 0, added.output

        result = _invoke(runner, ["invoice", "generate"], tmp_path=tmp_path, obj=obj)

        assert result.exit_code == 1, result.output
        out = json.loads(result.output)
        assert [r["client"] for r in out["refused"]] == ["Beta GmbH"]
        [issued] = out["invoices"]
        assert [m["invoice_number"] for m in out["invoice_matching"]["matched"]] == [
            issued["invoice_number"]
        ]
        assert self._invoice_status(
            runner, tmp_path, obj, issued["invoice_number"]) == "paid"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_equal_invoices_use_entry_then_client_entity(self, mock_pdf, runner, tmp_path):
        obj = self._ctx(tmp_path)
        _seed_invoicing(
            obj.db_path,
            'accounting_path = "."\ninvoice_output = "invoices"\n'
            'next_invoice_number = 1\ndefault_entity = "base"\n'
            '[companies.base]\nname = "Base Co"\nbank_account = "Assets:Bank:Checking"\n'
            'payment_detection_enabled = true\npayment_detection_ledger = "default"\n'
            'payment_detection_income_account = "Income:Consulting"\n'
            '[companies.business]\nname = "Business Co"\nbank_account = "Assets:Bank:Business"\n'
            'payment_detection_enabled = true\npayment_detection_ledger = "default"\n'
            'payment_detection_income_account = "Income:Consulting"\n'
            '[clients.acme]\nname = "Acme Corp"\nentity = "business"\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n',
        )
        _seed_monarch(obj.db_path, self._MONARCH_TOML +
                      '\n[monarch.accounts]\nBusiness = "Assets:Bank:Business"\n')
        for extra_args in (["--entity", "base"], []):
            created = _invoke(
                runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8", *extra_args],
                tmp_path=tmp_path, obj=obj,
            )
            assert created.exit_code == 0, created.output
        business_credit = self._credit(1200, payee="Business payment")
        business_credit["account"]["displayName"] = "Business"
        out = self._sync(runner, tmp_path, obj, [self._credit(1200), business_credit])
        matching = out["profiles"][0]["invoice_matching"]
        assert [m["invoice_number"] for m in matching["matched"]] == [
            "INV-000001", "INV-000002",
        ]
        assert "review" not in matching
        for number in ("INV-000001", "INV-000002"):
            assert self._invoice_status(runner, tmp_path, obj, number) == "paid"

    @pytest.mark.parametrize("two_profiles", [False, True])
    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_card_refund_reports_bank_account_diagnostic(
        self, mock_pdf, runner, tmp_path, two_profiles,
    ):
        obj = self._ctx(tmp_path)
        monarch = self._MONARCH_TOML + '\n[monarch.accounts]\nCard = "Liabilities:Card"\n'
        if two_profiles:
            other = tmp_path / "other.beancount"
            other.write_text("")
            obj.users["default"].ledgers.append({"name": "other", "path": other})
            monarch += '\n[monarch.profiles.other]\nledger = "other"\n'
        _seed_monarch(obj.db_path, monarch)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
                tmp_path=tmp_path, obj=obj)
        credit = self._credit(1200)
        credit["account"]["displayName"] = "Card"
        out = self._sync(runner, tmp_path, obj, [credit])
        assert out["profiles"][0]["invoice_matching"] == {
            "note": "no synced credit landed in an invoicing bank account (Assets:Bank:Checking)",
        }
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"
        assert sum("invoice_matching" in profile for profile in out["profiles"]) == 1

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_matching_credit_marks_the_invoice_paid(self, mock_pdf, runner, tmp_path):
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])
        matching = out["profiles"][0]["invoice_matching"]
        assert [m["invoice_number"] for m in matching["matched"]] == ["INV-000001"]
        assert self._invoice_status(runner, tmp_path, obj) == "paid"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_an_unrelated_ledger_error_does_not_disable_matching(
        self, mock_pdf, runner, tmp_path,
    ):
        """ISSUE-1284: one error anywhere in the detection ledger used to skip
        the entity for the whole run, with only a log line to say so."""
        obj = self._ctx(tmp_path)
        ledger = tmp_path / "main.beancount"
        ledger.write_text(ledger.read_text() + (
            '\n2024-02-01 * "Filing fee"\n'
            '  Expenses:NeverOpened  25.00 USD\n'
            '  Assets:Bank:Checking\n'
        ))
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
                tmp_path=tmp_path, obj=obj)

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])
        matching = out["profiles"][0]["invoice_matching"]
        assert [m["invoice_number"] for m in matching["matched"]] == ["INV-000001"]
        assert "skipped" not in matching
        assert self._invoice_status(runner, tmp_path, obj) == "paid"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_skipped_entity_is_reported_in_the_sync_result(
        self, mock_pdf, runner, tmp_path,
    ):
        """ISSUE-1284: a skip reaches the output, not only the server log."""
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
                tmp_path=tmp_path, obj=obj)
        from istota.money import db
        with db.get_db(obj.db_path) as conn:
            conn.execute("UPDATE invoicing_companies"
                         " SET payment_detection_income_account = 'Income:Retainer'")

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])
        matching = out["profiles"][0]["invoice_matching"]
        assert matching["skipped"] == [{
            "entity": "default",
            "reason": "Payment detection income account not declared in ledger: Income:Retainer",
        }]
        assert "matched" not in matching
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

        # A run that brought in no credit has nothing a skip kept from matching.
        out = self._sync(runner, tmp_path, obj, [self._credit(-40.00, payee="Coffee")])
        assert "invoice_matching" not in out["profiles"][0]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_manual_item_invoice_is_settled_by_its_payment(self, mock_pdf, runner, tmp_path):
        """ISSUE-1221: a `--item` line is a `_manual` entry, which no service
        names, and the eligibility check dropped the whole invoice for it."""
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "4",
                         "--item", '"March retainer" 600'],
                tmp_path=tmp_path, obj=obj)
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])
        matching = out["profiles"][0]["invoice_matching"]
        assert [m["invoice_number"] for m in matching["matched"]] == ["INV-000001"]
        assert self._invoice_status(runner, tmp_path, obj) == "paid"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_an_invoice_with_an_unconfigured_service_is_not_matched(
        self, mock_pdf, runner, tmp_path,
    ):
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
                tmp_path=tmp_path, obj=obj)
        _set_entry(obj.data_dir, 0, service="retired")

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])
        assert "invoice_matching" not in out["profiles"][0]
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_no_ledger_posting_on_the_auto_match(self, mock_pdf, runner, tmp_path):
        """The sync already booked the income; matching must not book it again.

        The client has ``ledger_posting = true``, so routing the auto-match
        through `invoice paid`'s posting path would add a second transaction
        here and fail this.
        """
        obj = self._ctx(tmp_path)
        ledger = tmp_path / "main.beancount"
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        self._sync(runner, tmp_path, obj, [self._credit(1200.00)])
        # One transaction in the ledger: the synced credit. No income posting
        # from the payment recording on top of it. Count transaction headers
        # rather than the payee, which also appears in the monarch-id.
        assert ledger.read_text().count('* "') == 1

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_non_matching_credit_leaves_the_invoice_open(self, mock_pdf, runner, tmp_path):
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        out = self._sync(runner, tmp_path, obj, [self._credit(999.00)])
        assert "invoice_matching" not in out["profiles"][0]
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_ambiguous_amount_is_flagged_not_guessed(self, mock_pdf, runner, tmp_path):
        obj = self._ctx(tmp_path)
        for _ in range(2):
            _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
                tmp_path=tmp_path, obj=obj)

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])
        matching = out["profiles"][0]["invoice_matching"]
        assert "matched" not in matching
        assert matching["review"][0]["candidates"] == ["INV-000001", "INV-000002"]
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"
        assert self._invoice_status(runner, tmp_path, obj, "INV-000002") == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_dry_run_does_not_mark_anything_paid(self, mock_pdf, runner, tmp_path):
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)],
            extra_args=["--dry-run"])
        assert "invoice_matching" not in out["profiles"][0]
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_no_match_invoices_flag_disables_it(self, mock_pdf, runner, tmp_path):
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)],
            extra_args=["--no-match-invoices"])
        assert "invoice_matching" not in out["profiles"][0]
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_tolerance_option_widens_the_match(self, mock_pdf, runner, tmp_path):
        """A wire fee shaves a few dollars off what lands in the account."""
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        out = self._sync(runner, tmp_path, obj, [self._credit(1185.00)],
            extra_args=["--tolerance", "15"])
        assert out["profiles"][0]["invoice_matching"]["matched"]
        assert self._invoice_status(runner, tmp_path, obj) == "paid"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_debit_of_the_same_size_never_matches(self, mock_pdf, runner, tmp_path):
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        out = self._sync(runner, tmp_path, obj, [self._credit(-1200.00)])
        assert "invoice_matching" not in out["profiles"][0]
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_second_sync_does_not_rematch_a_paid_invoice(self, mock_pdf, runner, tmp_path):
        """Dedup keeps the credit out of ``imported``, and the invoice is closed."""
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        credit = self._credit(1200.00)
        self._sync(runner, tmp_path, obj, [credit])
        out = self._sync(runner, tmp_path, obj, [credit])
        assert "invoice_matching" not in out["profiles"][0]
        assert self._invoice_status(runner, tmp_path, obj) == "paid"

    def test_matching_is_skipped_without_invoicing_config(self, runner, tmp_path):
        """Monarch configured, invoicing not — the sync must still succeed."""
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}])
        _seed_monarch(obj.db_path, self._MONARCH_TOML)

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])
        assert out["status"] == "ok"
        assert "invoice_matching" not in out["profiles"][0]

    def _add_work(self, runner, tmp_path, obj, when, qty="8"):
        _invoke(runner, [
            "work", "add", "--date", when, "--client", "acme",
            "--service", "dev", "--qty", qty,
        ], tmp_path=tmp_path, obj=obj)

    def _strip_issue_date(self, tmp_path):
        """Give the invoice the date the work-log import gives a legacy one.

        An invoice raised before issue dates were stored has none, and the
        import dates it at the latest work billed: it cannot predate that.
        """
        from istota.money.work import load_work_entries

        latest = max(e.date for e in load_work_entries(tmp_path) if e.invoice == "INV-000001")
        _set_invoice(tmp_path, issue_date=latest.isoformat())

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_legacy_invoice_falls_back_to_the_latest_work_billed(
        self, mock_pdf, runner, tmp_path,
    ):
        """No stored issue date: the bound is the latest work, not the earliest.

        Taking the earliest instead would let a credit that landed mid-period
        settle an invoice raised at the end of it.
        """
        obj = self._ctx(tmp_path)
        self._add_work(runner, tmp_path, obj, "2026-01-05", qty="4")
        self._add_work(runner, tmp_path, obj, "2026-01-20", qty="4")
        _invoke(runner, ["invoice", "generate", "--period", "2026-01"],
            tmp_path=tmp_path, obj=obj)
        self._strip_issue_date(tmp_path)

        # $1,200 total; the credit lands between the two work entries.
        credit = self._credit(1200.00)
        credit["date"] = "2026-01-10"
        out = self._sync(runner, tmp_path, obj, [credit])
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"
        matching = out["profiles"][0]["invoice_matching"]
        assert "matched" not in matching
        assert "issued after this payment" in matching["review"][0]["reason"]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_legacy_invoice_still_matches_a_credit_after_its_last_work(
        self, mock_pdf, runner, tmp_path,
    ):
        """The fallback must stay usable, not just safe.

        Under the stored issue date this credit would be rejected — the
        invoice was really raised today. With no date recorded, the loose
        bound is all there is and the match still has to land.
        """
        obj = self._ctx(tmp_path)
        self._add_work(runner, tmp_path, obj, "2026-01-05", qty="4")
        self._add_work(runner, tmp_path, obj, "2026-01-20", qty="4")
        _invoke(runner, ["invoice", "generate", "--period", "2026-01"],
            tmp_path=tmp_path, obj=obj)
        self._strip_issue_date(tmp_path)

        credit = self._credit(1200.00)
        credit["date"] = "2026-02-01"
        out = self._sync(runner, tmp_path, obj, [credit])
        assert out["profiles"][0]["invoice_matching"]["matched"]
        assert self._invoice_status(runner, tmp_path, obj) == "paid"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_credit_before_the_invoice_was_issued_is_not_a_match(
        self, mock_pdf, runner, tmp_path,
    ):
        """ISSUE-256: the bound is the issue date, not the last work billed.

        January work invoiced months later. A credit that landed in February
        is in the gap between the last work and the issue date: the invoice
        did not exist yet, so it cannot be what that credit paid for. Before
        the stored issue date this was admitted, and being the only open
        invoice at that amount was enough to settle it.
        """
        obj = self._ctx(tmp_path)
        self._add_work(runner, tmp_path, obj, "2026-01-05", qty="4")
        self._add_work(runner, tmp_path, obj, "2026-01-20", qty="4")
        # Generation stamps today, which is well after the billed work.
        _invoke(runner, ["invoice", "generate", "--period", "2026-01"],
            tmp_path=tmp_path, obj=obj)

        credit = self._credit(1200.00)
        credit["date"] = "2026-02-10"
        out = self._sync(runner, tmp_path, obj, [credit])
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"
        # Not settled, but not silent either: the amount fits to the cent.
        matching = out["profiles"][0]["invoice_matching"]
        assert "matched" not in matching
        assert "issued after this payment" in matching["review"][0]["reason"]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_credit_on_the_issue_date_matches(self, mock_pdf, runner, tmp_path):
        """The bound is inclusive: a credit the day the invoice went out fits.

        The issue date is moved back to a day *before* the latest work billed,
        which is a shape the old latest-work bound could not produce. A credit
        on that day would have been rejected under the old rule, so this can
        only pass off the stored date.
        """
        obj = self._ctx(tmp_path)
        self._add_work(runner, tmp_path, obj, "2026-01-05", qty="4")
        self._add_work(runner, tmp_path, obj, "2026-01-20", qty="4")
        _invoke(runner, ["invoice", "generate", "--period", "2026-01"],
            tmp_path=tmp_path, obj=obj)
        _set_invoice(tmp_path, issue_date="2026-01-10")

        credit = self._credit(1200.00)
        credit["date"] = "2026-01-10"
        out = self._sync(runner, tmp_path, obj, [credit])
        assert out["profiles"][0]["invoice_matching"]["matched"]
        assert self._invoice_status(runner, tmp_path, obj) == "paid"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_an_entry_hand_added_to_an_issued_invoice_keeps_its_date(
        self, mock_pdf, runner, tmp_path,
    ):
        """`work update --invoice` must not drag the invoice forward to today.

        Stamping today would push the bound past a payment that really did
        settle the invoice — the one way this change could reject a real
        payment, which the bound it replaced never could.
        """
        from datetime import date as _date
        from istota.money.work import load_work_entries

        obj = self._ctx(tmp_path)
        self._add_work(runner, tmp_path, obj, "2026-01-05", qty="4")
        _invoke(runner, ["invoice", "generate", "--period", "2026-01"],
            tmp_path=tmp_path, obj=obj)
        _set_invoice(tmp_path, issue_date="2026-01-31")

        # A forgotten entry, attached to the invoice that already went out.
        self._add_work(runner, tmp_path, obj, "2026-01-06", qty="4")
        uninvoiced = [e for e in load_work_entries(tmp_path) if not e.invoice]
        assert len(uninvoiced) == 1
        _invoke(runner, ["work", "update", str(uninvoiced[0].id),
            "--invoice", "INV-000001"], tmp_path=tmp_path, obj=obj)
        assert {e.invoice_date for e in load_work_entries(tmp_path)} == {_date(2026, 1, 31)}

        credit = self._credit(1200.00)
        credit["date"] = "2026-02-01"
        out = self._sync(runner, tmp_path, obj, [credit])
        assert out["profiles"][0]["invoice_matching"]["matched"]
        assert self._invoice_status(runner, tmp_path, obj) == "paid"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_an_entry_hand_added_to_a_legacy_invoice_takes_its_imported_date(
        self, mock_pdf, runner, tmp_path,
    ):
        """The imported date is the invoice's, so a later entry does not move it."""
        from datetime import date as _date
        from istota.money.work import load_work_entries

        obj = self._ctx(tmp_path)
        self._add_work(runner, tmp_path, obj, "2026-01-05", qty="4")
        _invoke(runner, ["invoice", "generate", "--period", "2026-01"],
            tmp_path=tmp_path, obj=obj)
        self._strip_issue_date(tmp_path)

        self._add_work(runner, tmp_path, obj, "2026-01-20", qty="4")
        uninvoiced = [e for e in load_work_entries(tmp_path) if not e.invoice]
        _invoke(runner, ["work", "update", str(uninvoiced[0].id),
            "--invoice", "INV-000001"], tmp_path=tmp_path, obj=obj)
        assert {e.invoice_date for e in load_work_entries(tmp_path)} == {_date(2026, 1, 5)}

        credit = self._credit(1200.00)
        credit["date"] = "2026-02-01"
        out = self._sync(runner, tmp_path, obj, [credit])
        assert out["profiles"][0]["invoice_matching"]["matched"]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_invoice_with_an_unknown_service_is_not_matchable(
        self, mock_pdf, runner, tmp_path,
    ):
        """`build_line_items` skips unknown services, understating the total.

        A $1,200 invoice whose $600 of work lost its service key would
        otherwise look like a $600 invoice and be settled by an unrelated
        $600 credit.
        """
        obj = self._ctx(tmp_path)
        self._add_work(runner, tmp_path, obj, "2026-01-05", qty="4")
        self._add_work(runner, tmp_path, obj, "2026-01-06", qty="4")
        _invoke(runner, ["invoice", "generate", "--period", "2026-01"],
            tmp_path=tmp_path, obj=obj)

        # Drop one entry's service out of the config's known set.
        _set_entry(tmp_path, 0, service="retired-service")

        # Dated today, so the date filter admits it and the understated total
        # below is the only thing that can reject it.
        out = self._sync(runner, tmp_path, obj, [self._credit(600.00)])
        assert "invoice_matching" not in out["profiles"][0]
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_race_that_settles_the_invoice_first_is_reported_not_claimed(
        self, mock_pdf, runner, tmp_path,
    ):
        """Open invoices are read without the work lock, so this gap is real."""
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        with patch("istota.money.work.mark_paid", return_value=0):
            out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])

        matching = out["profiles"][0]["invoice_matching"]
        assert "matched" not in matching
        assert "already settled or voided" in matching["review"][0]["reason"]

    def test_non_finite_tolerance_is_refused_before_anything_runs(
        self, runner, tmp_path,
    ):
        obj = self._ctx(tmp_path)
        for bad in ("nan", "inf", "-1"):
            result = _invoke(runner, ["sync-monarch", "--tolerance", bad],
                tmp_path=tmp_path, obj=obj)
            output = json.loads(result.output)
            assert output["status"] == "error", bad
            assert "tolerance" in output["error"], bad

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_run_scheduled_can_turn_matching_off(self, mock_pdf, runner, tmp_path):
        """Without this the only off switch also skips the ledger sync."""
        obj = self._ctx(tmp_path)
        obj.users["default"].monarch_config_path = tmp_path / "monarch.toml"
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        with patch("istota.money.core.transactions.fetch_monarch_transactions") as fetch:
            fetch.return_value = [self._credit(1200.00)]
            result = _invoke(runner, ["run-scheduled", "--no-match-invoices"],
                tmp_path=tmp_path, obj=obj)

        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        # The ledger sync still ran.
        assert out["monarch"]["profiles"][0]["transaction_count"] == 1
        assert "invoice_matching" not in out["monarch"]["profiles"][0]
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_broken_work_file_does_not_fail_the_scheduled_run(
        self, mock_pdf, runner, tmp_path,
    ):
        """Matching runs before invoice generation; it must not abort the run."""
        obj = self._ctx(tmp_path)
        obj.users["default"].monarch_config_path = tmp_path / "monarch.toml"
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        with patch("istota.money.work.load_work_entries",
                   side_effect=ValueError("malformed year file")), \
             patch("istota.money.core.transactions.fetch_monarch_transactions") as fetch:
            fetch.return_value = [self._credit(1200.00)]
            result = _invoke(runner, ["run-scheduled"], tmp_path=tmp_path, obj=obj)

        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["monarch"]["profiles"][0]["transaction_count"] == 1
        assert "invoice_matching" not in out["monarch"]["profiles"][0]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_locked_work_store_does_not_fail_the_sync(self, mock_pdf, runner, tmp_path):
        """A ledger sync that succeeded must not report failure over this."""
        import sqlite3

        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        with patch("istota.money.work.mark_paid",
                   side_effect=sqlite3.OperationalError("database is locked: held")):
            out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])

        assert out["status"] == "ok"
        matching = out["profiles"][0]["invoice_matching"]
        assert "matched" not in matching
        assert "held" in matching["review"][0]["reason"]
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_flat_result_shape_carries_the_matching(self, mock_pdf, runner, tmp_path):
        """`--ledger` naming a ledger no profile targets returns a flat result.

        `_sync_results` handles that shape, but every other test here seeds a
        matching profile and reads `out["profiles"][0]`.
        """
        other = tmp_path / "other.beancount"
        other.write_text("2024-01-01 open Income:Consulting\n"
                         "2024-01-01 open Assets:Bank:Checking\n")
        obj = self._ctx(tmp_path)
        obj.users["default"].ledgers.append({"name": "other", "path": other})
        from istota.money import db
        with db.get_db(obj.db_path) as conn:
            conn.execute("UPDATE invoicing_companies SET payment_detection_ledger = 'other'")
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)],
            extra_args=["--ledger", "OTHER"])
        assert out["ledger"] == "other"
        assert "profiles" not in out
        assert [m["invoice_number"] for m in out["invoice_matching"]["matched"]] \
            == ["INV-000001"]
        assert self._invoice_status(runner, tmp_path, obj) == "paid"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_imported_is_not_part_of_the_output(self, mock_pdf, runner, tmp_path):
        """Plumbing for the matcher, not a per-transaction dump into a prompt."""
        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])
        assert "imported" not in out["profiles"][0]
        # Still reported, just as a count.
        assert out["profiles"][0]["transaction_count"] == 1

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_imported_is_stripped_when_matching_is_off(self, mock_pdf, runner, tmp_path):
        obj = self._ctx(tmp_path)
        out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)],
            extra_args=["--no-match-invoices"])
        assert "imported" not in out["profiles"][0]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_blocked_work_store_does_not_fail_the_sync(
        self, mock_pdf, runner, tmp_path,
    ):
        """The read side gets the same best-effort guarantee as the write side."""
        from istota.money.work import WorkStoreBlocked

        obj = self._ctx(tmp_path)
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        with patch("istota.money.work.list_invoices",
                   side_effect=WorkStoreBlocked("work log migration blocked: bad row")):
            out = self._sync(runner, tmp_path, obj, [self._credit(1200.00)])

        assert out["status"] == "ok"
        assert out["profiles"][0]["transaction_count"] == 1
        assert "invoice_matching" not in out["profiles"][0]

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_one_invoice_contested_across_two_profiles_is_not_settled(
        self, mock_pdf, runner, tmp_path,
    ):
        """Two profiles, each booking a different credit that fits one invoice.

        Tag filters route one credit to each profile. Matching per profile
        would let whichever ran first settle the invoice and leave the other
        silently unreported, with profile order deciding which.
        """
        biz = tmp_path / "biz.beancount"
        biz.write_text("2024-01-01 open Income:Consulting\n"
                       "2024-01-01 open Assets:Bank:Checking\n")
        personal = tmp_path / "personal.beancount"
        personal.write_text("")
        obj = _make_context(tmp_path, ledgers=[
            {"name": "biz", "path": biz}, {"name": "personal", "path": personal},
        ])
        _seed_invoicing(
            obj.db_path,
            'accounting_path = "."\n'
            'invoice_output = "invoices"\n'
            'next_invoice_number = 1\n\n'
            '[company]\nname = "Test Co"\n'
            'payment_detection_enabled = true\npayment_detection_ledger = "biz"\n'
            'payment_detection_income_account = "Income:Consulting"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[clients.acme.invoicing]\nledger_posting = false\n\n'
            '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
            'income_account = "Income:Dev"\n',
        )
        _seed_monarch(
            obj.db_path,
            '[monarch]\nsession_id = "sid"\ncsrftoken = "csrf"\n\n'
            '[monarch.sync]\nlookback_days = 30\n\n'
            '[monarch.categories]\nConsulting = "Income:Consulting"\n\n'
            '[monarch.profiles.business]\nledger = "biz"\n\n'
            '[monarch.profiles.business.tags]\ninclude = ["business"]\n\n'
            '[monarch.profiles.personal]\nledger = "biz"\n\n'
            '[monarch.profiles.personal.tags]\ninclude = ["personal"]\n',
        )
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        out = self._sync(runner, tmp_path, obj, [
            self._credit(1200.00, payee="Acme Corp", tags=["business"]),
            self._credit(1200.00, payee="Northwind Ltd", tags=["personal"]),
        ])

        # One credit booked per profile, and both fit INV-000001.
        assert [p["transaction_count"] for p in out["profiles"]] == [1, 1]
        for profile in out["profiles"]:
            matching = profile["invoice_matching"]
            assert "matched" not in matching
            assert "2 payments fit INV-000001" in matching["review"][0]["reason"]
        assert self._invoice_status(runner, tmp_path, obj) == "outstanding"

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_run_scheduled_matches_too(self, mock_pdf, runner, tmp_path):
        """The daily cron path is where this matters most."""
        obj = self._ctx(tmp_path)
        obj.users["default"].monarch_config_path = tmp_path / "monarch.toml"
        _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
            tmp_path=tmp_path, obj=obj)

        with patch("istota.money.core.transactions.fetch_monarch_transactions") as fetch:
            fetch.return_value = [self._credit(1200.00)]
            result = _invoke(runner, ["run-scheduled"], tmp_path=tmp_path, obj=obj)

        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        matching = out["monarch"]["profiles"][0]["invoice_matching"]
        assert [m["invoice_number"] for m in matching["matched"]] == ["INV-000001"]
        assert self._invoice_status(runner, tmp_path, obj) == "paid"


class TestRunScheduled:
    """End-to-end CliRunner coverage for `run-scheduled` — mirrors
    `tests/test_feeds_cli.py::TestPoll.test_run_scheduled_polls_due_feeds`
    so wiring regressions (TypeError from pass-decorator collisions, etc.)
    are caught at the same shape of layer.
    """

    _MONARCH_TOML = (
        '[monarch]\nsession_id = "sid"\ncsrftoken = "csrf"\n\n'
        '[monarch.sync]\nlookback_days = 30\n\n'
        '[monarch.profiles.default]\nledger = "default"\n'
    )

    def test_run_scheduled_no_monarch_no_invoicing(self, runner, tmp_path):
        """No monarch_config and no invoicing — succeeds with the
        no-invoicing message, doesn't blow up on wiring."""
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        result = _invoke(runner, ["run-scheduled"], tmp_path=tmp_path,
            ledgers=[{"name": "default", "path": ledger}])
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["status"] == "ok"
        assert "No invoicing config" in out["message"]
        assert "monarch" not in out

    def test_run_scheduled_skip_monarch(self, runner, tmp_path):
        """--skip-monarch path — succeeds even with monarch_config set."""
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        # monarch_config_path set (so the monarch branch would normally fire),
        # but --skip-monarch suppresses it.
        obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}],
            monarch_config_path=tmp_path / "monarch.toml")
        _seed_monarch(obj.db_path, self._MONARCH_TOML)
        result = _invoke(runner, ["run-scheduled", "--skip-monarch"],
            tmp_path=tmp_path, obj=obj)
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["status"] == "ok"
        assert "monarch" not in out

    def test_run_scheduled_rolls_up_monarch_error(self, runner, tmp_path):
        """ISSUE-069: a monarch sync failure must surface as outer
        envelope status='error' so the scheduler's JSON-error detector
        and any alerting layer fire, instead of nesting the failure
        invisibly under out['monarch']."""
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}],
            monarch_config_path=tmp_path / "monarch.toml")
        _seed_monarch(obj.db_path, self._MONARCH_TOML)

        with patch("istota.money.core.transactions.sync_all_profiles") as mock_sync:
            mock_sync.return_value = {"status": "error", "error": "auth failed"}
            result = _invoke(runner, ["run-scheduled"], tmp_path=tmp_path, obj=obj)

        assert result.exit_code == 1, result.output
        out = json.loads(result.output)
        assert out["status"] == "error"
        assert "auth failed" in out["error"]
        assert out["monarch"]["status"] == "error"

    def test_run_scheduled_partial_error_on_per_profile_failure(self, runner, tmp_path):
        """When sync_all_profiles returns ok but one of its profiles
        failed, surface as partial_error so logs reflect the issue."""
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}],
            monarch_config_path=tmp_path / "monarch.toml")
        _seed_monarch(obj.db_path, self._MONARCH_TOML)

        with patch("istota.money.core.transactions.sync_all_profiles") as mock_sync:
            mock_sync.return_value = {
                "status": "ok",
                "profiles": [
                    {"name": "personal", "ledger": "main", "status": "ok"},
                    {"name": "business", "ledger": "biz", "status": "error", "error": "ledger not found"},
                ],
            }
            result = _invoke(runner, ["run-scheduled"], tmp_path=tmp_path, obj=obj)

        # partial_error is not a hard failure — exit 0, but the envelope
        # records the per-profile breakage for logs/alerting.
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["status"] == "partial_error"
        assert "business" in out["monarch_errors"]


class TestHelp:
    def test_main_help(self, runner):
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "Money" in result.output

    def test_work_help(self, runner, tmp_path):
        # Descending into a subgroup runs the root cli() callback first, which
        # requires an injected Context with users.
        obj = _make_context(tmp_path)
        result = runner.invoke(cli, ["-u", "default", "work", "--help"], obj=obj)
        assert result.exit_code == 0
        assert "add" in result.output
        assert "list" in result.output
        assert "remove" in result.output
        assert "update" in result.output

    def test_invoice_help(self, runner, tmp_path):
        obj = _make_context(tmp_path)
        result = runner.invoke(cli, ["-u", "default", "invoice", "--help"], obj=obj)
        assert result.exit_code == 0
        assert "generate" in result.output
        assert "list" in result.output
        assert "paid" in result.output
        assert "create" in result.output
        assert "void" in result.output


class TestInjectedContext:
    """Callers (the istota money skill) build a Context and inject via obj=."""

    def test_pre_built_context_skips_load_context(self, runner, tmp_path):
        """When obj has users, the cli() group does not try to load a config file."""
        from istota.money.cli import Context, UserContext, cli

        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        obj = Context()
        obj.users["alice"] = UserContext(
            data_dir=tmp_path,
            ledgers=[{"name": "main", "path": ledger}],
        )
        obj.activate_user("alice")

        # No -c flag, no MONEY_CONFIG env var — load_context would normally
        # find nothing, but the injected obj is preferred.
        result = runner.invoke(cli, ["-u", "alice", "list"], obj=obj)
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["ledger_count"] == 1


class TestBackfillIds:
    def test_backfill_ids_command(self, runner, tmp_path):
        ledger = tmp_path / "ledgers" / "main.beancount"
        ledger.parent.mkdir(parents=True)
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food\n\n"
            '2024-02-01 * "Acme" "Coffee"\n'
            "  Expenses:Food   5.00 USD\n"
            "  Assets:Bank:Checking\n"
        )
        result = _invoke(runner, ["backfill-ids"], tmp_path=tmp_path,
            ledgers=[{"name": "default", "path": ledger}])
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert output["stamped"] == 1
        assert 'id: "' in ledger.read_text()


class TestEditTransactionCLI:
    def test_edit_transaction_command(self, runner, tmp_path):
        ledger = tmp_path / "ledgers" / "main.beancount"
        ledger.parent.mkdir(parents=True)
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food:Coffee\n"
            "2024-01-01 open Expenses:Food:Restaurants\n\n"
            '2024-02-01 * "Acme" "Coffee"\n'
            '  id: "txn-1"\n'
            "  Expenses:Food:Coffee   5.00 USD\n"
            "  Assets:Bank:Checking\n"
        )
        result = _invoke(runner, [
            "edit-transaction", "--id", "txn-1",
            "--old-account", "Expenses:Food:Coffee", "--old-position", "5.00 USD",
            "--account", "Expenses:Food:Restaurants",
        ], tmp_path=tmp_path, ledgers=[{"name": "default", "path": ledger}])
        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        assert output["status"] == "ok"
        assert "Expenses:Food:Restaurants" in ledger.read_text()

    def test_account_without_old_account_exits_nonzero(self, runner, tmp_path):
        # ISSUE-1007: reported ok and stamped `edited:` while changing nothing.
        ledger = tmp_path / "ledgers" / "main.beancount"
        ledger.parent.mkdir(parents=True)
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food:Coffee\n"
            "2024-01-01 open Expenses:Food:Restaurants\n\n"
            '2024-02-01 * "Acme" "Coffee"\n'
            '  id: "txn-1"\n'
            "  Expenses:Food:Coffee   5.00 USD\n"
            "  Assets:Bank:Checking\n"
        )
        before = ledger.read_text()
        result = _invoke(runner, [
            "edit-transaction", "--id", "txn-1",
            "--account", "Expenses:Food:Restaurants",
        ], tmp_path=tmp_path, ledgers=[{"name": "default", "path": ledger}])
        assert result.exit_code == 1, result.output
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "--old-account" in output["error"]
        assert ledger.read_text() == before

    def test_edit_transaction_not_found_exits_nonzero(self, runner, tmp_path):
        ledger = tmp_path / "ledgers" / "main.beancount"
        ledger.parent.mkdir(parents=True)
        ledger.write_text("2024-01-01 open Assets:Bank:Checking\n")
        result = _invoke(runner, [
            "edit-transaction", "--id", "nope",
            "--account", "Expenses:X",
        ], tmp_path=tmp_path, ledgers=[{"name": "default", "path": ledger}])
        assert result.exit_code == 1
        assert json.loads(result.output)["status"] == "error"


class TestSyncMonarchLoadsRules:
    """Stage 3's two CLI rule-loading entry points.

    `_sync_monarch_ledgers`' `--ledger` path either syncs the matching
    profiles or falls back to a flat sync for a ledger no profile claims —
    and that fallback is the only way a profile-less ledger is synced on a
    deployment that has profiles.
    """

    # A profile on some *other* ledger, so `has_monarch_data` is true and
    # the deployment is the one the profile-less fallback branch exists for.
    _TOML_WITH_OTHER_PROFILE = (
        '[monarch]\nsession_id = "s"\ncsrftoken = "c"\n\n'
        '[monarch.sync]\ndefault_account = "Assets:Bank:Checking"\n\n'
        '[monarch.profiles.other]\nledger = "unrelated"\n'
    )

    def _txn(self, category="Meals", account="Visa"):
        return {
            "id": "mon-1", "date": "2026-07-13",
            "merchant": {"name": "Hi Tops"},
            "category": {"name": category},
            "account": {"displayName": account},
            "amount": -35.0, "notes": "", "tags": [],
        }

    def _rule(self, db_path, ledger, target):
        config_store.create_transaction_rule(
            db_path, source="monarch-api", priority=10,
            conditions=[{"field": "category", "op": "iexact", "value": "Meals"}],
            actions=[{"type": "book", "ledger": ledger, "slot": "posting",
                      "account": target}],
        )

    def _sync(self, runner, tmp_path, obj, args=()):
        with patch(
            "istota.money.core.transactions.fetch_monarch_transactions"
        ) as fetch:
            fetch.return_value = [self._txn()]
            return _invoke(
                runner, ["sync-monarch", "--no-match-invoices", *args],
                tmp_path=tmp_path, obj=obj,
            )

    def test_the_profile_less_ledger_fallback_loads_rules(self, runner, tmp_path):
        """A ledger no profile claims still gets the rules in its scope."""
        ledger = tmp_path / "personal.beancount"
        ledger.write_text("")
        obj = _make_context(
            tmp_path, ledgers=[{"name": "personal", "path": ledger}],
        )
        # A deployment that *has* profiles, none of which claims this
        # ledger: the only shape in which the fallback branch runs.
        _seed_monarch(obj.db_path, self._TOML_WITH_OTHER_PROFILE)
        self._rule(obj.db_path, "personal", "Expenses:Business:Meals")

        result = self._sync(runner, tmp_path, obj, ["--ledger", "personal"])

        assert result.exit_code == 0, result.output
        assert "Expenses:Business:Meals" in ledger.read_text()

    def test_a_sync_beside_another_is_skipped(self, runner, tmp_path, monkeypatch):
        """#1542: both would read a row as not booked yet and book it twice."""
        ledger = tmp_path / "personal.beancount"
        ledger.write_text("")
        obj = _make_context(
            tmp_path, ledgers=[{"name": "personal", "path": ledger}],
        )
        _seed_monarch(obj.db_path, self._TOML_WITH_OTHER_PROFILE)
        monkeypatch.setattr(money_cli, "IMPORT_LOCK_WAIT_SECONDS", 0.05)

        with intake_ops.import_lock(obj.db_path):
            result = self._sync(runner, tmp_path, obj, ["--ledger", "personal"])
            assert json.loads(result.output) == {"status": "skipped", "reason": "busy"}
            assert ledger.read_text() == ""

        self._sync(runner, tmp_path, obj, ["--ledger", "personal"])
        assert "Hi Tops" in ledger.read_text()

    def test_the_daily_run_waits_its_turn(self, runner, tmp_path):
        """A user's own sync job at the same time must not cost the daily run
        the ledgers that job does not cover."""
        ledger = tmp_path / "unrelated.beancount"
        ledger.write_text("")
        obj = _make_context(
            tmp_path, ledgers=[{"name": "unrelated", "path": ledger}],
        )
        _seed_monarch(obj.db_path, self._TOML_WITH_OTHER_PROFILE)
        held, tried = threading.Event(), threading.Event()
        real_lock = intake_ops.import_lock

        def hold():
            with real_lock(obj.db_path):
                held.set()
                tried.wait(10)
                time.sleep(0.2)

        def lock(*args, **kwargs):
            tried.set()
            return real_lock(*args, **kwargs)

        holder = threading.Thread(target=hold)
        holder.start()
        assert held.wait(10)
        with patch(
            "istota.money.core.transactions.fetch_monarch_transactions"
        ) as fetch, patch.object(intake_ops, "import_lock", lock):
            fetch.return_value = [self._txn()]
            result = _invoke(
                runner, ["run-scheduled", "--skip-fx", "--no-match-invoices"],
                tmp_path=tmp_path, obj=obj,
            )
        holder.join(10)
        assert json.loads(result.output)["monarch"]["status"] == "ok", result.output
        assert "Hi Tops" in ledger.read_text()

    def test_a_switch_that_finished_while_the_sync_waited_wins(self, tmp_path):
        obj = _make_context(tmp_path)
        _seed_monarch(obj.db_path, self._TOML_WITH_OTHER_PROFILE)
        with (
            patch.object(config_store, "monarch_intake_mode",
                         side_effect=["profiles", "store", "store"]),
            patch.object(money_cli, "_sync_monarch_profiles") as legacy,
            patch("istota.money.monarch_intake.sync_to_store",
                  return_value={"status": "ok", "profiles": []}) as store,
        ):
            money_cli._sync_monarch_ledgers(obj, False, None)
        store.assert_called_once()
        legacy.assert_not_called()

    def test_a_csv_import_beside_a_sync_is_refused(self, runner, tmp_path, monkeypatch):
        ledger = tmp_path / "personal.beancount"
        ledger.write_text("")
        csv = tmp_path / "export.csv"
        csv.write_text("Date,Merchant,Category,Account,Amount\n")
        obj = _make_context(tmp_path, ledgers=[{"name": "personal", "path": ledger}])
        config_store.init_db(obj.db_path)
        monkeypatch.setattr(money_cli, "IMPORT_LOCK_WAIT_SECONDS", 0.05)
        with (
            intake_ops.import_lock(obj.db_path),
            patch("istota.money.core.transactions.import_csv") as core_import,
        ):
            result = _invoke(
                runner, ["import-csv", str(csv), "--account", "Assets:Bank:Checking"],
                tmp_path=tmp_path, obj=obj,
            )
        assert json.loads(result.output)["busy"] is True
        core_import.assert_not_called()

    def test_an_unmigrated_store_is_reported_rather_than_raised(self, runner, tmp_path):
        """ISSUE-1280: with no v1 fallback the sync refuses, as an answer, so
        `run-scheduled` still goes on to its invoicing."""
        ledger = tmp_path / "personal.beancount"
        ledger.write_text("")
        obj = _make_context(
            tmp_path, ledgers=[{"name": "personal", "path": ledger}],
        )
        _seed_monarch(obj.db_path, self._TOML_WITH_OTHER_PROFILE)
        with patch.object(config_store, "_rules_v2_migrated", return_value=False):
            result = self._sync(runner, tmp_path, obj, ["--ledger", "personal"])

        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "transaction rules are not migrated yet" in result.output
        assert ledger.read_text() == ""

    def test_a_differently_cased_ledger_argument_still_matches(
        self, runner, tmp_path,
    ):
        """The scope name comes from the config list, the rule from the store.

        The two spellings are allowed to differ, so the comparison folds case.
        An exact match here selects no ledger-scoped rule and is
        indistinguishable from the user having written none.
        """
        ledger = tmp_path / "personal.beancount"
        ledger.write_text("")
        obj = _make_context(
            tmp_path, ledgers=[{"name": "Personal", "path": ledger}],
        )
        _seed_monarch(obj.db_path, self._TOML_WITH_OTHER_PROFILE)
        # Stored lowercase, config says "Personal", argument says "personal".
        self._rule(obj.db_path, "personal", "Expenses:Business:Meals")

        result = self._sync(runner, tmp_path, obj, ["--ledger", "personal"])

        assert result.exit_code == 0, result.output
        assert "Expenses:Business:Meals" in ledger.read_text()

    def test_the_matching_profile_branch_loads_rules(self, runner, tmp_path):
        ledger = tmp_path / "business.beancount"
        ledger.write_text("")
        obj = _make_context(
            tmp_path, ledgers=[{"name": "business", "path": ledger}],
        )
        _seed_monarch(
            obj.db_path,
            '[monarch]\nsession_id = "s"\ncsrftoken = "c"\n\n'
            '[monarch.sync]\ndefault_account = "Assets:Bank:Checking"\n\n'
            '[monarch.profiles.biz]\nledger = "business"\n'
            'default_account = "Assets:Biz"\n',
        )
        self._rule(obj.db_path, "business", "Expenses:Business:Meals")

        result = self._sync(runner, tmp_path, obj, ["--ledger", "business"])

        assert result.exit_code == 0, result.output
        assert "Expenses:Business:Meals" in ledger.read_text()

    def test_the_all_profiles_branch_loads_rules(self, runner, tmp_path):
        ledger = tmp_path / "business.beancount"
        ledger.write_text("")
        obj = _make_context(
            tmp_path, ledgers=[{"name": "business", "path": ledger}],
        )
        _seed_monarch(
            obj.db_path,
            '[monarch]\nsession_id = "s"\ncsrftoken = "c"\n\n'
            '[monarch.sync]\ndefault_account = "Assets:Bank:Checking"\n\n'
            '[monarch.profiles.biz]\nledger = "business"\n'
            'default_account = "Assets:Biz"\n',
        )
        self._rule(obj.db_path, "business", "Expenses:Business:Meals")

        result = self._sync(runner, tmp_path, obj)

        assert result.exit_code == 0, result.output
        assert "Expenses:Business:Meals" in ledger.read_text()

    def test_import_csv_loads_rules_for_the_named_ledger(self, runner, tmp_path):
        ledger = tmp_path / "personal.beancount"
        ledger.write_text("")
        csv_path = tmp_path / "export.csv"
        csv_path.write_text(
            "Date,Merchant,Category,Account,Original Statement,Notes,Amount,Tags\n"
            "2026-07-13,Hi Tops,Meals,Visa,HI TOPS,,-35.00,\n"
        )
        obj = _make_context(
            tmp_path, ledgers=[{"name": "personal", "path": ledger}],
        )
        config_store.create_transaction_rule(
            obj.db_path, source="", priority=10,
            conditions=[{"field": "category", "op": "iexact", "value": "Meals"}],
            actions=[{"type": "book", "ledger": "personal", "slot": "posting",
                      "account": "Expenses:Business:Meals"}],
        )

        result = _invoke(
            runner,
            ["import-csv", str(csv_path), "--account", "Assets:Fallback",
             "--ledger", "personal"],
            tmp_path=tmp_path, obj=obj,
        )

        assert result.exit_code == 0, result.output
        assert "Expenses:Business:Meals" in ledger.read_text()


class TestInvoiceRecordVoid:
    """A number voided before void records existed gets one after the fact."""

    @staticmethod
    def _fake_pdf(html, output_path, **kwargs):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"%PDF-1.4")

    def _with_gap(self, runner, tmp_path, ctx):
        """INV-000001 and INV-000003 issued, INV-000002 skipped with its PDF left behind."""
        with patch("istota.money.core.invoicing.generate_invoice_pdf", self._fake_pdf):
            _invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "8"],
                tmp_path=tmp_path, obj=ctx)
            config_store.set_next_invoice_number(ctx.db_path, 3)
            third = json.loads(_invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "2"],
                tmp_path=tmp_path, obj=ctx).output)
        assert third["invoice_number"] == "INV-000003"
        pdf = Path(third["file"]).with_name("Invoice-000002-08_30_2026.pdf")
        pdf.write_bytes(b"%PDF-1.4")
        return pdf

    def _record(self, runner, tmp_path, ctx, number="INV-000002", *extra):
        result = _invoke(runner, [
            "invoice", "record-void", number, "--client", "acme", "--date", "2026-08-30",
            "--total", "689", "--voided-on", "2026-09-14", *extra,
        ], tmp_path=tmp_path, obj=ctx)
        return json.loads(result.output)

    def _listed(self, runner, tmp_path, ctx):
        return json.loads(_invoke(runner, ["invoice", "list", "--all"],
            tmp_path=tmp_path, obj=ctx).output)

    def test_a_gap_is_recorded_voided_and_listed(self, runner, tmp_path, invoicing_ctx):
        pdf = self._with_gap(runner, tmp_path, invoicing_ctx)

        output = self._record(runner, tmp_path, invoicing_ctx, "INV-000002",
            "--reason", "reissued as 3", "--replaced-by", "INV-000003")
        assert output["status"] == "ok", output
        renamed = pdf.with_name("Invoice-000002-08_30_2026-VOID.pdf")
        assert not pdf.exists() and renamed.exists()
        assert output["pdf_path"] == str(renamed)

        listed = self._listed(runner, tmp_path, invoicing_ctx)
        rows = {row["invoice_number"]: row for row in listed["invoices"]}
        voided = rows["INV-000002"]
        assert voided["status"] == "voided"
        assert voided["date"] == "2026-08-30"
        assert voided["total"] == 689.0
        assert voided["voided_at"].startswith("2026-09-14")
        assert voided["void_reason"] == "reissued as 3"
        assert voided["replaced_by"] == ["INV-000003"]
        assert listed["outstanding_count"] == 2

        work = json.loads(_invoke(runner, ["work", "list", "--uninvoiced"],
            tmp_path=tmp_path, obj=invoicing_ctx).output)
        assert work["count"] == 0

        with patch("istota.money.core.invoicing.generate_invoice_pdf", self._fake_pdf):
            nxt = json.loads(_invoke(runner, ["invoice", "create", "acme", "-s", "dev", "-q", "1"],
                tmp_path=tmp_path, obj=invoicing_ctx).output)
        assert nxt["invoice_number"] == "INV-000004"

    def test_a_bare_number_is_accepted(self, runner, tmp_path, invoicing_ctx):
        self._with_gap(runner, tmp_path, invoicing_ctx)
        output = self._record(runner, tmp_path, invoicing_ctx, "2")
        assert output["status"] == "ok", output
        assert output["invoice_number"] == "INV-000002"

    @pytest.mark.parametrize("number, message", [
        ("INV-000001", "already exists"),
        ("INV-000009", "not a gap"),
    ])
    def test_only_a_past_gap_can_be_recorded(self, runner, tmp_path, invoicing_ctx, number, message):
        self._with_gap(runner, tmp_path, invoicing_ctx)
        before = self._listed(runner, tmp_path, invoicing_ctx)
        output = self._record(runner, tmp_path, invoicing_ctx, number)
        assert output["status"] == "error"
        assert message in output["error"]
        assert self._listed(runner, tmp_path, invoicing_ctx) == before

    def test_an_existing_series_number_is_taken_as_written(self, runner, tmp_path, invoicing_ctx):
        from istota.money.work import add_work_entry

        add_work_entry(invoicing_ctx.data_dir, "2026-08-01", "acme", "dev", qty=1,
                       invoice="FV/1/2026")
        output = self._record(runner, tmp_path, invoicing_ctx, "FV/1/2026")
        assert output["status"] == "error"
        assert "FV/1/2026 already exists" in output["error"]

    def test_a_refusal_writes_nothing_and_keeps_the_pdf(self, runner, tmp_path, invoicing_ctx):
        pdf = self._with_gap(runner, tmp_path, invoicing_ctx)
        output = self._record(runner, tmp_path, invoicing_ctx, "INV-000002",
            "--replaced-by", "INV-000008")
        assert output["status"] == "error"
        assert "INV-000008" in output["error"]
        assert pdf.exists()
        numbers = [r["invoice_number"] for r in self._listed(runner, tmp_path, invoicing_ctx)["invoices"]]
        assert "INV-000002" not in numbers

    def test_an_unknown_client_is_an_error(self, runner, tmp_path, invoicing_ctx):
        self._with_gap(runner, tmp_path, invoicing_ctx)
        result = _invoke(runner, [
            "invoice", "record-void", "INV-000002", "--client", "nobody", "--date", "2026-08-30",
            "--total", "689", "--voided-on", "2026-09-14",
        ], tmp_path=tmp_path, obj=invoicing_ctx)
        output = json.loads(result.output)
        assert output["status"] == "error"
        assert "nobody" in output["error"]


class TestInvoiceFilesStayInTheUsersTree:
    """ISSUE-775: void, record-void and create reach PDFs only below the user root.

    alice's ``invoices/generated`` (or its year folder) is a link into bob's
    tree, which holds a PDF under the same invoice number.
    """

    TOML = (
        'accounting_path = "books"\n'
        'invoice_output = "invoices/generated"\n'
        'next_invoice_number = 1\n\n'
        '[company]\nname = "Test Co"\naddress = "123 Main"\n\n'
        '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
        '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
        'income_account = "Income:Dev"\n'
    )

    @pytest.fixture
    def world(self, tmp_path):
        user_root = tmp_path / "Users" / "alice"
        data_dir = user_root / "Istota" / "money"
        (data_dir / "books").mkdir(parents=True)
        db_path = data_dir / "data" / "money.db"
        db_path.parent.mkdir()
        config_store.init_db(db_path)
        _seed_invoicing(db_path, self.TOML)
        obj = Context()
        obj.users["alice"] = UserContext(
            data_dir=data_dir, ledgers=[], db_path=db_path, user_root=user_root,
        )
        obj.activate_user("alice")
        bob_gen = tmp_path / "Users" / "bob" / "Istota" / "money" / "invoices" / "generated"
        (bob_gen / "2026").mkdir(parents=True)
        victim = bob_gen / "2026" / "Invoice-000001-01_05_2026.pdf"
        victim.write_bytes(b"%PDF bob")
        (data_dir / "invoices").mkdir()
        (data_dir / "invoices" / "generated").symlink_to(bob_gen, target_is_directory=True)
        return obj, data_dir, victim

    @staticmethod
    def _issue(data_dir, number):
        from datetime import date

        from istota.money.work import add_work_entry, create_invoice, load_work_entries, write_transaction

        add_work_entry(data_dir, "2026-01-02", "acme", "dev", qty=1, description=number)
        uid = next(e.uid for e in load_work_entries(data_dir) if e.description == number)
        with write_transaction(data_dir) as conn:
            create_invoice(
                conn, number=number, client="acme", entity="", group_name="",
                issue_date=date(2026, 1, 5), total=150.0, entry_uids=[uid], pdf_path="",
            )

    def _run(self, runner, obj, *args):
        result = runner.invoke(cli, ["-u", "alice", *args], obj=obj)
        return json.loads(result.output)

    @pytest.mark.parametrize("delete", [False, True])
    def test_void_leaves_the_other_users_pdf_alone(self, runner, world, delete):
        obj, data_dir, victim = world
        self._issue(data_dir, "INV-000001")
        args = ["invoice", "void", "INV-000001"] + (["--delete-pdf"] if delete else [])
        output = self._run(runner, obj, *args)
        assert output["status"] == "ok", output
        assert victim.read_bytes() == b"%PDF bob"
        assert sorted(p.name for p in victim.parent.iterdir()) == [victim.name]
        assert not output["pdf_path"]
        assert not output.get("pdf_deleted")

    def test_record_void_leaves_the_other_users_pdf_alone(self, runner, world):
        obj, data_dir, victim = world
        self._issue(data_dir, "INV-000002")
        output = self._run(
            runner, obj, "invoice", "record-void", "INV-000001", "--client", "acme",
            "--date", "2026-01-05", "--total", "150", "--voided-on", "2026-01-10",
        )
        assert output["status"] == "ok", output
        assert victim.read_bytes() == b"%PDF bob"
        assert sorted(p.name for p in victim.parent.iterdir()) == [victim.name]
        assert not output["pdf_path"]

    def test_create_writes_nothing_into_the_other_users_tree(self, runner, world, monkeypatch):
        from tests.support import weasyprint_stub

        weasyprint_stub.install(monkeypatch)
        obj, data_dir, victim = world
        output = self._run(runner, obj, "invoice", "create", "acme", "-s", "dev", "-q", "1")
        assert output["status"] == "error", output
        assert sorted(p.name for p in victim.parent.parent.rglob("*")) == ["2026", victim.name]

    @staticmethod
    def _stub_weasyprint(monkeypatch):
        from tests.support import weasyprint_stub

        weasyprint_stub.install(monkeypatch)

    def test_generate_writes_nothing_into_the_other_users_tree(self, runner, world, monkeypatch):
        from datetime import date

        from istota.money.work import add_work_entry

        self._stub_weasyprint(monkeypatch)
        obj, data_dir, victim = world
        add_work_entry(data_dir, date.today().isoformat(), "acme", "dev", qty=1)
        output = self._run(runner, obj, "invoice", "generate")
        assert output["status"] == "error", output
        assert sorted(p.name for p in victim.parent.parent.rglob("*")) == ["2026", victim.name]

    def test_run_scheduled_writes_nothing_into_the_other_users_tree(
        self, runner, world, monkeypatch,
    ):
        from datetime import date, timedelta

        from istota.money.work import add_work_entry

        self._stub_weasyprint(monkeypatch)
        obj, data_dir, victim = world
        config = config_store.load_invoicing(obj.db_path)
        config.clients["acme"].schedule = "monthly"
        config.clients["acme"].schedule_day = 1
        config_store.save_invoicing(obj.db_path, config)
        previous = (date.today().replace(day=1) - timedelta(days=1)).replace(day=1)
        add_work_entry(data_dir, previous.isoformat(), "acme", "dev", qty=1)

        # A refused publish raises out of the scheduled run, as any record failure does.
        result = runner.invoke(cli, ["-u", "alice", "run-scheduled"], obj=obj)
        assert result.exit_code != 0, result.output
        assert sorted(p.name for p in victim.parent.parent.rglob("*")) == ["2026", victim.name]


class TestPolishRateSources:
    """ISSUE-1397: `[money] fx_sources` decides whether issuing asks NBP for a rate."""

    @pytest.fixture
    def polish(self, tmp_path, monkeypatch):
        from datetime import date, timedelta

        from istota.money.core import fx, invoicing
        from istota.money.work import add_work_entry

        obj = _make_context(tmp_path)
        _seed_invoicing(
            obj.db_path,
            'accounting_path = "."\ninvoice_output = "invoices"\nnext_invoice_number = 1\n'
            'default_entity = "jdg"\n\n'
            '[companies.jdg]\nname = "JDG"\ncurrency = "PLN"\njurisdiction = "PL"\n'
            'tax_id = "5260000005"\nvat_status = "exempt_subjective"\n\n'
            '[clients.alpine]\nname = "Alpine"\ncountry = "CH"\ncurrency = "USD"\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 100\n',
        )
        config = config_store.load_invoicing(obj.db_path)
        config.clients["alpine"].schedule = "monthly"
        config.clients["alpine"].schedule_day = 1
        config_store.save_invoicing(obj.db_path, config)
        previous = date.today().replace(day=1) - timedelta(days=1)
        add_work_entry(tmp_path, previous.isoformat(), "alpine", "dev", qty=1)
        fetched: list = []

        def fail(*args, **_kwargs):
            fetched.append(args)
            raise fx.FxFetchError("HTTP 503")

        monkeypatch.setattr(fx, "fetch_rates", fail)
        monkeypatch.setattr(invoicing, "generate_invoice_pdf", lambda *a, **k: None)
        return obj, fetched

    @pytest.mark.parametrize("command", [
        ["invoice", "generate"],
        ["invoice", "create", "alpine", "--item", "Licence 300"],
        ["run-scheduled", "--skip-monarch", "--skip-fx"],
    ])
    @pytest.mark.parametrize("sources, asks", [(("NBP",), True), ((), False), (("ECB",), False)])
    def test_issuing(self, runner, tmp_path, polish, command, sources, asks):
        obj, fetched = polish
        obj.users["default"] = replace(obj.users["default"], fx_sources=sources)
        obj.activate_user("default")
        result = _invoke(runner, command, tmp_path=tmp_path, obj=obj)
        assert bool(fetched) is asks, result.output
        assert ("could not be fetched" in result.output) is asks
        assert ("fx_sources" in result.output) is not asks

    @pytest.mark.parametrize("sources, asks", [(("NBP",), True), ((), False)])
    def test_the_revenue_register(self, runner, tmp_path, polish, sources, asks):
        from istota.money import db
        from istota.money.work import ensure_store

        obj, fetched = polish
        obj.users["default"] = replace(obj.users["default"], fx_sources=sources)
        obj.activate_user("default")
        snapshot = {
            "jurisdiction": "PL", "issue_date": "2027-05-10", "currency": "USD",
            "sale": {"date": "2027-05-10", "period": None}, "net_total": "100.00",
            "lines": [{"net": "100.00", "ryczalt_rate": "12"}], "totals": [],
        }
        with db.get_db(ensure_store(tmp_path)) as conn:
            conn.execute(
                "INSERT INTO invoices (number, client, entity, issue_date, total, status, "
                "created_at, tax_json) VALUES ('FV/1', 'alpine', 'jdg', '2027-05-10', 100, "
                "'open', '2027-05-10T10:00:00Z', ?)",
                (json.dumps(snapshot),),
            )
        result = _invoke(runner, ["revenue-register", "--entity", "jdg", "--year", "2027"],
                         tmp_path=tmp_path, obj=obj)
        assert "no NBP rate for USD" in result.output
        assert bool(fetched) is asks
