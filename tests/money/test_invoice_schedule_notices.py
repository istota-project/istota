"""Scheduled invoicing reports to the bell: generation, failures, reminders
and overdue notices (ISSUE-1310)."""

from datetime import date, timedelta
from unittest.mock import patch

import sqlite3

import pytest
from click.testing import CliRunner

from istota import db as framework_db
from istota.config import Config, UserConfig
from istota.money import config_store, db
from istota.money.cli import cli
from istota.money.invoice_notices import next_generation, overdue_due, reminders_due
from istota.notifications import sources
from istota.storage import get_user_bot_path
from tests.money.test_cli import _make_context, _seed_invoicing

_INVOICING = (
    'accounting_path = "."\ninvoice_output = "invoices"\nnext_invoice_number = 1\n\n'
    '[company]\nname = "Test Co"\n\n'
    '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
    '[clients.acme.invoicing]\nschedule = "monthly"\nday = 10\nreminder_days = 3\n'
    'ledger_posting = false\n\n'
    '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
)


@pytest.fixture
def setup(tmp_path):
    config = Config(db_path=tmp_path / "framework.db", workspace_path=tmp_path / "mount",
                    users={"alice": UserConfig()})
    framework_db.init_db(config.db_path)
    workspace = config.workspace_path / get_user_bot_path("alice", config.bot_dir_name).lstrip("/") / "money"
    workspace.mkdir(parents=True)
    target = config.module_db_path("alice", "money")
    ctx = _make_context(workspace, db_path=target, user="alice")
    ctx.framework_config = config
    ctx.framework_db_path = config.db_path
    _seed_invoicing(target, _INVOICING)
    db.init_db(target)
    sources.reset_registry()
    yield config, ctx
    sources.reset_registry()


def _run(ctx, *args):
    return CliRunner().invoke(cli, ["-u", "alice", *args], obj=ctx)


def _rows(config):
    with framework_db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM notifications WHERE source = 'invoice_schedule' ORDER BY id")]


def _add_work(ctx, when, qty="8"):
    result = _run(ctx, "work", "add", "-d", when.isoformat(), "-c", "acme", "-s", "dev", "-q", qty)
    assert result.exit_code == 0, result.output


def _overdue(*args):
    return overdue_due(*args)[0]


def _set_day(ctx, day, **fields):
    cfg = config_store.load_invoicing(ctx.db_path)
    cfg.clients["acme"].schedule_day = day
    for name, value in fields.items():
        setattr(cfg.clients["acme"], name, value)
    config_store.save_invoicing(ctx.db_path, cfg)


@patch("istota.money.core.invoicing.generate_invoice_pdf")
def test_generation_leaves_a_delivered_row_listing_the_invoices(mock_pdf, setup):
    config, ctx = setup
    # No reminder: late in a month, next month's window would be open.
    _set_day(ctx, 1, reminder_days=0)
    _add_work(ctx, date.today())
    with patch("istota.notifications.delivery.send_notification", return_value=True) as send:
        result = _run(ctx, "run-scheduled")
    assert result.exit_code == 0, result.output
    rows = [r for r in _rows(config) if r["dedup_key"].startswith("generated:")]
    assert len(rows) == 1
    assert "1 scheduled invoice generated, $1,200.00" in rows[0]["title"]
    assert "INV-000001: Acme Corp" in rows[0]["body"]
    assert send.call_count == 1
    assert "INV-000001" not in str(send.call_args)


@patch("istota.money.core.invoicing.generate_invoice_pdf")
def test_notices_name_amounts_in_the_invoice_currency(mock_pdf, setup):
    config, ctx = setup
    _set_day(ctx, 1, reminder_days=0, currency="CHF")
    _add_work(ctx, date.today())
    with patch("istota.notifications.delivery.send_notification", return_value=True):
        assert _run(ctx, "run-scheduled").exit_code == 0
    [generated] = [r for r in _rows(config) if r["dedup_key"].startswith("generated:")]
    assert generated["title"] == "1 scheduled invoice generated, CHF 1,200.00"
    assert generated["body"].endswith(", CHF 1,200.00")
    assert "$" not in generated["body"]

    with db.get_db(ctx.db_path) as conn:
        conn.execute("UPDATE invoices SET issue_date = ?",
                     ((date.today() - timedelta(days=40)).isoformat(),))
    with db.get_db(ctx.db_path) as conn:
        [overdue] = _overdue(config_store.load_invoicing(ctx.db_path), conn, ctx.data_dir,
                             date.today())
    assert overdue.currency == "CHF"


def test_a_generation_in_two_currencies_totals_each_apart():
    from istota.notifications.resolvers.invoice_schedule import _generated

    _key, title, body, *_ = _generated([
        {"invoice_number": "INV-000001", "client": "Acme", "total": 1200.0, "currency": "USD"},
        {"invoice_number": "FV/1/2026", "client": "Krak", "total": 500.0, "currency": "CHF"},
        {"invoice_number": "INV-000002", "client": "Beta", "total": 300.0, "currency": "USD"},
    ])
    assert title == "3 scheduled invoices generated, $1,500.00, CHF 500.00"
    assert "FV/1/2026: Krak, CHF 500.00" in body


def test_a_reminder_names_the_client_currency(setup):
    config, ctx = setup
    _set_day(ctx, 10, currency="EUR")
    cfg = config_store.load_invoicing(ctx.db_path)
    _add_work(ctx, date.today())
    with db.get_db(ctx.db_path) as conn:
        [reminder] = reminders_due(cfg, conn, ctx.data_dir, date.today().replace(day=8))
    assert reminder.currency == "EUR"


@patch("istota.money.core.invoicing.generate_invoice_pdf")
def test_dry_run_writes_no_rows(mock_pdf, setup):
    config, ctx = setup
    _set_day(ctx, 1)
    _add_work(ctx, date.today())
    result = _run(ctx, "run-scheduled", "--dry-run")
    assert result.exit_code == 0, result.output
    assert _rows(config) == []


def test_failed_generation_leaves_a_warning_row(setup):
    config, ctx = setup
    _set_day(ctx, 1, reminder_days=0)
    _add_work(ctx, date.today())
    with patch("istota.money.core.invoicing.generate_invoices_for_period",
               side_effect=RuntimeError("disk full")), \
         patch("istota.notifications.delivery.send_notification", return_value=True):
        result = _run(ctx, "run-scheduled")
    assert result.exit_code == 1, result.output
    assert '"generation_errors"' in result.output
    rows = _rows(config)
    assert len(rows) == 1
    assert rows[0]["severity"] == "warning"
    assert rows[0]["title"] == "Scheduled invoice for Acme Corp was not generated"
    assert rows[0]["dedup_key"] == f"failed:acme:{date.today().isoformat()[:7]}"
    assert "RuntimeError: disk full" in rows[0]["body"]
    assert "tries again on its next run" in rows[0]["body"]


@patch("istota.money.core.invoicing.generate_invoice_pdf")
def test_a_tax_refusal_goes_in_the_failure_notice(mock_pdf, setup):
    config, ctx = setup
    cfg = config_store.load_invoicing(ctx.db_path)
    # A Polish entity billing a business in another EU country, with no VAT-UE
    # number (fabricated, checksum-valid NIP).
    entity = cfg.companies[cfg.default_entity]
    entity.jurisdiction, entity.tax_id, entity.vat_status = "PL", "5260000005", "exempt_subjective"
    entity.currency = "PLN"
    cfg.clients["acme"].country = "DE"
    config_store.save_invoicing(ctx.db_path, cfg)
    _set_day(ctx, 1, reminder_days=0)
    _add_work(ctx, date.today())
    with patch("istota.notifications.delivery.send_notification", return_value=True):
        result = _run(ctx, "run-scheduled")
    assert result.exit_code == 1, result.output
    (row,) = _rows(config)
    assert row["title"] == "Scheduled invoice for Acme Corp was not generated"
    assert "Acme Corp: Set this entity's VAT-UE number" in row["body"]
    assert "InvoicesRefused" not in row["body"]
    with db.get_db(ctx.db_path) as conn:
        assert db.get_invoice_schedule_state(conn, "acme") is None
    mock_pdf.assert_not_called()


def test_invoices_issued_before_a_failure_are_reported(setup):
    from istota.money import work
    from istota.money.core.invoicing import check_scheduled_invoices
    from istota.money.core.models import ServiceConfig

    config, ctx = setup
    cfg = config_store.load_invoicing(ctx.db_path)
    cfg.clients["acme"].schedule_day = 1
    cfg.clients["acme"].reminder_days = 0
    cfg.clients["acme"].separate = ["ops"]
    cfg.services["ops"] = ServiceConfig(key="ops", display_name="Ops", rate=100.0, type="hours")
    config_store.save_invoicing(ctx.db_path, cfg)
    _add_work(ctx, date.today())
    added = _run(ctx, "work", "add", "-d", date.today().isoformat(), "-c", "acme", "-s", "ops", "-q", "1")
    assert added.exit_code == 0, added.output
    renders = []

    def pdf(*args, **kwargs):
        renders.append(1)
        if len(renders) == 2:
            raise RuntimeError("render failed")

    with patch("istota.money.core.invoicing.generate_invoice_pdf", side_effect=pdf), \
         patch("istota.notifications.delivery.send_notification", return_value=True):
        result = _run(ctx, "run-scheduled")
    assert result.exit_code == 0, result.output
    assert '"status": "partial_error"' in result.output
    issued = [i.number for i in work.list_invoices(ctx.data_dir, include_voided=False)]
    assert issued == ["INV-000001"]
    rows = {r["dedup_key"].split(":")[0]: r for r in _rows(config)}
    assert "INV-000001: Acme Corp" in rows["generated"]["body"]
    assert "waits for next month's run" in rows["failed"]["body"]
    # The body is true: the scheduler counts the month as done.
    with db.get_db(ctx.db_path) as conn:
        assert check_scheduled_invoices(cfg, conn, today=date.today(), data_dir=ctx.data_dir) == []


def test_next_generation_rolls_to_next_month_once_generated():
    from istota.money.core.models import ClientConfig

    client = ClientConfig(key="acme", name="Acme", schedule="monthly", schedule_day=31)
    assert next_generation(client, False, date(2026, 2, 3)) == date(2026, 2, 28)
    assert next_generation(client, True, date(2026, 2, 3)) == date(2026, 3, 31)
    assert next_generation(client, True, date(2026, 2, 28)) == date(2026, 3, 31)
    assert next_generation(client, False, date(2026, 12, 31)) == date(2027, 1, 31)


@patch("istota.money.core.invoicing.generate_invoice_pdf")
def test_no_reminder_for_a_month_already_invoiced_by_hand(mock_pdf, setup):
    config, ctx = setup
    created = _run(ctx, "invoice", "create", "acme", "-s", "dev", "-q", "2")
    assert created.exit_code == 0, created.output
    with db.get_db(ctx.db_path) as conn:
        conn.execute("UPDATE invoices SET issue_date = '2026-03-02'")
    _add_work(ctx, date(2026, 3, 3))
    invoicing = config_store.load_invoicing(ctx.db_path)
    with db.get_db(ctx.db_path) as conn:
        # The scheduler skips March, so the reminder waits for April's window.
        assert reminders_due(invoicing, conn, ctx.data_dir, date(2026, 3, 7)) == []
        due = reminders_due(invoicing, conn, ctx.data_dir, date(2026, 4, 7))
    assert [(r.generates_on, r.entry_count) for r in due] == [(date(2026, 4, 10), 1)]


def test_reminder_fires_once_in_the_window_and_not_before(setup):
    config, ctx = setup
    _add_work(ctx, date(2026, 3, 2))
    invoicing = config_store.load_invoicing(ctx.db_path)
    with db.get_db(ctx.db_path) as conn:
        assert reminders_due(invoicing, conn, ctx.data_dir, date(2026, 3, 6)) == []
        due = reminders_due(invoicing, conn, ctx.data_dir, date(2026, 3, 7))
        assert [(r.client_key, r.generates_on, r.entry_count, r.total) for r in due] == [
            ("acme", date(2026, 3, 10), 1, 1200.0)]
        conn.execute("INSERT INTO invoice_schedule_state (client_key, last_reminder_at) "
                     "VALUES ('acme', '2026-03-07 08:00:00')")
        conn.commit()
        assert reminders_due(invoicing, conn, ctx.data_dir, date(2026, 3, 8)) == []
        assert reminders_due(invoicing, conn, ctx.data_dir, date(2026, 3, 10)) == []
        # Next month's window opens again despite this month's reminder.
        assert len(reminders_due(invoicing, conn, ctx.data_dir, date(2026, 4, 7))) == 1


def test_reminder_window_crosses_into_the_previous_month(setup):
    config, ctx = setup
    _set_day(ctx, 1)
    invoicing = config_store.load_invoicing(ctx.db_path)
    with db.get_db(ctx.db_path) as conn:
        conn.execute("INSERT INTO invoice_schedule_state (client_key, last_generation_at) "
                     "VALUES ('acme', '2026-03-01 08:00:00')")
    with db.get_db(ctx.db_path) as conn:
        due = reminders_due(invoicing, conn, ctx.data_dir, date(2026, 3, 30))
    assert [(r.generates_on, r.entry_count) for r in due] == [(date(2026, 4, 1), 0)]


def test_reminder_days_zero_turns_reminders_off(setup):
    config, ctx = setup
    _set_day(ctx, 10, reminder_days=0)
    invoicing = config_store.load_invoicing(ctx.db_path)
    with db.get_db(ctx.db_path) as conn:
        assert reminders_due(invoicing, conn, ctx.data_dir, date(2026, 3, 9)) == []


def test_scheduled_reminder_is_written_once_and_says_when_nothing_will_bill(setup):
    config, ctx = setup
    today = date.today()
    _set_day(ctx, 28, reminder_days=40)
    with patch("istota.notifications.delivery.send_notification", return_value=True) as send:
        for _ in range(2):
            result = _run(ctx, "run-scheduled")
            assert result.exit_code == 0, result.output
    rows = [r for r in _rows(config) if r["dedup_key"].startswith("reminder:")]
    assert len(rows) == 1
    assert rows[0]["title"].startswith("Invoice for Acme Corp generates on ")
    assert "no uninvoiced work" in rows[0]["body"]
    assert send.call_count == 1
    with db.get_db(ctx.db_path) as conn:
        assert db.get_invoice_schedule_state(conn, "acme").last_reminder_at[:10] == today.isoformat()


@patch("istota.money.core.invoicing.generate_invoice_pdf")
def test_overdue_notice_fires_once_and_closes_on_payment(mock_pdf, setup):
    config, ctx = setup
    _set_day(ctx, 10, reminder_days=0)
    issued = date.today() - timedelta(days=40)
    created = _run(ctx, "invoice", "create", "acme", "-s", "dev", "-q", "2")
    assert created.exit_code == 0, created.output
    with db.get_db(ctx.db_path) as conn:
        conn.execute("UPDATE invoices SET issue_date = ?", (issued.isoformat(),))
    with patch("istota.notifications.delivery.send_notification", return_value=True) as send:
        for _ in range(2):
            assert _run(ctx, "run-scheduled", "--skip-monarch").exit_code == 0
    rows = [r for r in _rows(config) if r["dedup_key"].startswith("overdue:")]
    assert len(rows) == 1
    assert send.call_count == 1
    assert rows[0]["object_id"] == "INV-000001"

    sources._register_all()
    resolver = sources.get_resolver("invoice_schedule")
    row = sources.NotificationRow(
        id=rows[0]["id"], user_id="alice", source=rows[0]["source"],
        dedup_key=rows[0]["dedup_key"], object_type=rows[0]["object_type"],
        object_id=rows[0]["object_id"], severity=rows[0]["severity"], actionable=False,
        title=rows[0]["title"], body=rows[0]["body"],
    )
    with framework_db.get_db(config.db_path) as conn:
        view = resolver.resolve(config, conn, row)
    assert view is not None and "paid or voided" in view.status_note

    paid = _run(ctx, "invoice", "paid", "INV-000001", "-d", date.today().isoformat(), "--no-post")
    assert paid.exit_code == 0, paid.output
    with framework_db.get_db(config.db_path) as conn:
        assert resolver.resolve(config, conn, row) is None
    # The next run closes the row itself, so the badge stops counting it.
    assert _run(ctx, "run-scheduled", "--skip-monarch").exit_code == 0
    [closed] = [r for r in _rows(config) if r["dedup_key"].startswith("overdue:")]
    assert closed["state"] == "resolved"


def test_overdue_respects_grace_label_terms_and_none(setup):
    config, ctx = setup
    invoicing = config_store.load_invoicing(ctx.db_path)
    from istota.money.core.invoice_matching import OpenInvoice

    invoice = OpenInvoice(number="INV-000009", client="acme", date=date(2026, 1, 1), total=100.0)
    with patch("istota.money.invoice_review.open_invoices", return_value=[invoice]), \
         db.get_db(ctx.db_path) as conn:
        # Due 2026-01-31; overdue from the day after.
        assert _overdue(invoicing, conn, ctx.data_dir, date(2026, 1, 31)) == []
        assert [o.number for o in _overdue(invoicing, conn, ctx.data_dir, date(2026, 2, 1))] == ["INV-000009"]
        invoicing.days_until_overdue = 5
        assert _overdue(invoicing, conn, ctx.data_dir, date(2026, 2, 5)) == []
        assert len(_overdue(invoicing, conn, ctx.data_dir, date(2026, 2, 6))) == 1
        invoicing.clients["acme"].notifications = "none"
        assert _overdue(invoicing, conn, ctx.data_dir, date(2026, 3, 1)) == []
        invoicing.clients["acme"].notifications = ""
        invoicing.clients["acme"].terms = "NET 15"
        assert _overdue(invoicing, conn, ctx.data_dir, date(2026, 3, 1)) == []


def test_overdue_resolves_a_client_stored_in_another_case(setup):
    config, ctx = setup
    invoicing = config_store.load_invoicing(ctx.db_path)
    from istota.money.core.invoice_matching import OpenInvoice

    invoice = OpenInvoice(number="INV-000009", client="Acme", date=date(2026, 1, 1), total=100.0)
    with patch("istota.money.invoice_review.open_invoices", return_value=[invoice]), \
         db.get_db(ctx.db_path) as conn:
        found = _overdue(invoicing, conn, ctx.data_dir, date(2026, 6, 1))
    assert [(o.number, o.client_key) for o in found] == [("INV-000009", "acme")]


def test_a_failed_bell_write_records_no_reminder(setup):
    config, ctx = setup
    _set_day(ctx, 28, reminder_days=40)
    ctx.framework_db_path = None
    result = _run(ctx, "run-scheduled")
    assert result.exit_code == 0, result.output
    assert '"reminders"' in result.output
    with db.get_db(ctx.db_path) as conn:
        state = db.get_invoice_schedule_state(conn, "acme")
    assert state is None or state.last_reminder_at is None


def test_an_invoice_no_longer_open_loses_its_notice_record(setup):
    config, ctx = setup
    invoicing = config_store.load_invoicing(ctx.db_path)
    from istota.money.core.invoice_matching import OpenInvoice

    invoice = OpenInvoice(number="INV-000009", client="acme", date=date(2026, 1, 1), total=100.0)
    with db.get_db(ctx.db_path) as conn:
        db.mark_invoice_overdue_notified(conn, "INV-000009")
    with patch("istota.money.invoice_review.open_invoices", return_value=[]), \
         db.get_db(ctx.db_path) as conn:
        assert overdue_due(invoicing, conn, ctx.data_dir, date(2026, 3, 1)) == ([], ["INV-000009"])
    # Marked unpaid again: open once more, and overdue again.
    with patch("istota.money.invoice_review.open_invoices", return_value=[invoice]), \
         db.get_db(ctx.db_path) as conn:
        assert [o.number for o in _overdue(invoicing, conn, ctx.data_dir, date(2026, 3, 1))] == ["INV-000009"]


def test_a_refused_row_write_records_nothing(setup):
    config, ctx = setup
    _set_day(ctx, 28, reminder_days=40)
    with patch("istota.notifications.store.write_notification", return_value=None):
        result = _run(ctx, "run-scheduled")
    assert result.exit_code == 0, result.output
    assert '"reminders"' in result.output
    with db.get_db(ctx.db_path) as conn:
        state = db.get_invoice_schedule_state(conn, "acme")
    assert state is None or state.last_reminder_at is None


@patch("istota.money.core.invoicing.generate_invoice_pdf")
def test_marking_an_invoice_unpaid_clears_its_notice_record(mock_pdf, setup):
    config, ctx = setup
    assert _run(ctx, "invoice", "create", "acme", "-s", "dev", "-q", "2").exit_code == 0
    assert _run(ctx, "invoice", "paid", "INV-000001", "-d", date.today().isoformat(),
                "--no-post").exit_code == 0
    with db.get_db(ctx.db_path) as conn:
        db.mark_invoice_overdue_notified(conn, "INV-000001")
    unpaid = _run(ctx, "invoice", "unpaid", "INV-000001")
    assert unpaid.exit_code == 0, unpaid.output
    with db.get_db(ctx.db_path) as conn:
        assert db.get_notified_overdue_invoices(conn) == set()


def test_a_notice_check_that_fails_marks_the_run_partial(setup):
    config, ctx = setup
    _set_day(ctx, 28, reminder_days=0)
    with patch("istota.money.invoice_review.open_invoices", side_effect=RuntimeError("unreadable")):
        result = _run(ctx, "run-scheduled", "--skip-monarch")
    assert result.exit_code == 0, result.output
    assert '"status": "partial_error"' in result.output
    assert "overdue: RuntimeError: unreadable" in result.output


def test_no_money_write_lock_is_held_while_notices_are_delivered(setup):
    config, ctx = setup
    _set_day(ctx, 28, reminder_days=40)
    with db.get_db(ctx.db_path) as conn:
        # Not open, so the run's sweep deletes it before the bell work.
        db.mark_invoice_overdue_notified(conn, "INV-000777")
    locked = []

    def send(*args, **kwargs):
        other = sqlite3.connect(str(ctx.db_path), timeout=0.2)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
            locked.append(False)
        except sqlite3.OperationalError:
            locked.append(True)
        finally:
            other.close()
        return True

    with patch("istota.notifications.delivery.send_notification", side_effect=send):
        result = _run(ctx, "run-scheduled", "--skip-monarch")
    assert result.exit_code == 0, result.output
    assert locked == [False]


class TestAVoidedInvoiceStillCountsItsMonth:
    """ISSUE-1405: a hand-made invoice counted only through its work entries, so
    voiding it had the next scheduled run bill the work it released."""

    JAN_20 = date(2026, 1, 20)

    def _issue(self, ctx, *args):
        with patch("istota.money.core.invoicing.generate_invoice_pdf"):
            result = _run(ctx, "invoice", *args)
        assert result.exit_code == 0, result.output
        from istota.money import work

        return work.list_invoices(ctx.data_dir)[-1].number

    def _void(self, ctx, number, *args):
        result = _run(ctx, "invoice", "void", number, *args)
        assert result.exit_code == 0, result.output

    def _scheduled(self, ctx):
        """The daily run's new invoices."""
        import json

        with patch("istota.money.core.invoicing.generate_invoice_pdf"), \
             patch("istota.notifications.delivery.send_notification", return_value=True):
            result = _run(ctx, "run-scheduled")
        assert result.exit_code == 0, result.output
        return [i["invoice_number"] for i in json.loads(result.output).get("invoices", [])]

    def _date(self, ctx, number, day):
        with db.get_db(ctx.db_path) as conn:
            conn.execute("UPDATE invoices SET issue_date = ? WHERE number = ?",
                         (day.isoformat(), number))

    def _due(self, ctx, today):
        from istota.money.core.invoicing import check_scheduled_invoices

        with db.get_db(ctx.db_path) as conn:
            return check_scheduled_invoices(
                config_store.load_invoicing(ctx.db_path), conn, today=today, data_dir=ctx.data_dir)

    def test_the_next_run_leaves_the_released_work_for_a_replacement(self, setup):
        _config, ctx = setup
        _set_day(ctx, 1, reminder_days=0)
        number = self._issue(ctx, "create", "acme", "-s", "dev", "-q", "8")
        _add_work(ctx, date.today())
        self._void(ctx, number)

        assert self._scheduled(ctx) == []
        assert self._issue(ctx, "generate") != number

    def test_the_schedule_goes_on_with_the_next_month(self, setup):
        _config, ctx = setup
        _set_day(ctx, 1)
        _add_work(ctx, self.JAN_20)
        # Issued while the client had no schedule, so no state is stored.
        _set_day(ctx, 1, schedule="on-demand")
        number = self._issue(ctx, "generate")
        self._date(ctx, number, self.JAN_20)
        _set_day(ctx, 1, schedule="monthly")

        for void in (False, True):
            if void:
                self._void(ctx, number)
            assert self._due(ctx, date(2026, 1, 21)) == []
            assert self._due(ctx, date(2026, 2, 1)) == ["acme"]
            assert self._due(ctx, date(2027, 1, 21)) == ["acme"]

    @pytest.mark.parametrize("voided", [0, 1])
    def test_one_of_two_invoices_of_the_month_voided(self, setup, voided):
        _config, ctx = setup
        _set_day(ctx, 1, reminder_days=0)
        numbers = [self._issue(ctx, "create", "acme", "-s", "dev", "-q", qty) for qty in "12"]
        self._void(ctx, numbers[voided])

        assert self._scheduled(ctx) == []

    def test_a_paid_invoice_voided_by_force(self, setup):
        _config, ctx = setup
        _set_day(ctx, 1, reminder_days=0)
        ledger = ctx.data_dir / "main.beancount"
        ledger.write_text(
            'option "operating_currency" "USD"\n2020-01-01 open Assets:Bank\n'
            "2020-01-01 open Income:Dev\n2020-01-01 open Income:Services\n"
        )
        ctx.users["alice"].ledgers = [{"name": "main", "path": ledger}]
        ctx.activate_user("alice")
        _set_day(ctx, 1, ledger_posting=True)
        number = self._issue(ctx, "create", "acme", "--item", "Licence 300")
        paid = _run(ctx, "invoice", "paid", number, "-d", date.today().isoformat(),
                    "-b", "Assets:Bank")
        assert paid.exit_code == 0, paid.output
        assert "Payment for" in ledger.read_text()
        _add_work(ctx, date.today())
        self._void(ctx, number, "--force")

        assert "Payment for" not in ledger.read_text()
        assert self._scheduled(ctx) == []

    def test_another_clients_void_counts_for_that_client_only(self, setup):
        from dataclasses import replace

        _config, ctx = setup
        cfg = config_store.load_invoicing(ctx.db_path)
        cfg.clients["beta"] = replace(cfg.clients["acme"], key="beta", name="Beta")
        config_store.save_invoicing(ctx.db_path, cfg)
        _set_day(ctx, 1, reminder_days=0)
        _add_work(ctx, date.today())
        self._void(ctx, self._issue(ctx, "create", "beta", "-s", "dev", "-q", "1"))

        assert len(self._scheduled(ctx)) == 1


class TestAnEmptyScheduleDaySettlesTheMonth:
    """ISSUE-1419: a client with nothing to bill on its day stayed due, so work
    logged later in the month was billed the next morning."""

    @pytest.fixture(autouse=True)
    def _day_ten(self, setup):
        _set_day(setup[1], 10)

    def _scheduled(self, ctx, today, *args, exit_code=0):
        """The daily run on ``today``: its new invoices and its whole answer."""
        import json

        class Clock(date):
            @classmethod
            def today(cls):
                return today

        with patch("istota.money.core.invoicing.generate_invoice_pdf"), \
             patch("istota.notifications.delivery.send_notification", return_value=True), \
             patch("istota.money.cli.date", Clock), \
             patch("istota.money.core.invoicing.date", Clock):
            result = _run(ctx, "run-scheduled", "--skip-monarch", "--skip-fx", *args)
        assert result.exit_code == exit_code, result.output
        out = json.loads(result.output)
        return out.get("invoices", []), out

    def _state(self, ctx):
        with db.get_db(ctx.db_path) as conn:
            return db.get_invoice_schedule_state(conn, "acme")

    def test_the_next_invoice_bills_everything_since(self, setup):
        config, ctx = setup
        assert self._scheduled(ctx, date(2026, 1, 10))[0] == []
        _add_work(ctx, date(2026, 1, 10), "1")
        # A second run on the day, the next mornings and the month's last day.
        for day in (10, 11, 21, 31):
            assert self._scheduled(ctx, date(2026, 1, day))[0] == []
            if day == 11:
                _add_work(ctx, date(2026, 1, 20), "2")
        _add_work(ctx, date(2026, 2, 3), "4")
        assert self._scheduled(ctx, date(2026, 2, 9))[0] == []
        [invoice] = self._scheduled(ctx, date(2026, 2, 10))[0]
        assert invoice["total"] == 7 * 150.0
        assert self._scheduled(ctx, date(2026, 2, 11))[0] == []
        # Nobody was told about the empty day.
        assert not [r for r in _rows(config) if r["dedup_key"].startswith("failed:")]

    def test_a_day_the_server_was_off_leaves_the_month_open(self, setup):
        _config, ctx = setup
        assert self._scheduled(ctx, date(2026, 1, 9))[0] == []
        _add_work(ctx, date(2026, 1, 12))
        assert len(self._scheduled(ctx, date(2026, 1, 13))[0]) == 1

    def test_the_first_look_after_a_missed_day_settles_the_month(self, setup):
        _config, ctx = setup
        assert self._scheduled(ctx, date(2026, 1, 15))[0] == []
        _add_work(ctx, date(2026, 1, 20))
        assert self._scheduled(ctx, date(2026, 1, 21))[0] == []

    @pytest.mark.parametrize("broken", [
        "istota.money.core.invoicing.generate_invoices_for_period",
        "istota.money.db.set_invoice_schedule_empty",
    ])
    def test_a_failed_run_leaves_the_month_open(self, setup, broken):
        config, ctx = setup
        with patch(broken, side_effect=sqlite3.OperationalError("database is locked")):
            self._scheduled(ctx, date(2026, 1, 10), exit_code=1)
        [row] = [r for r in _rows(config) if r["dedup_key"].startswith("failed:")]
        assert "tries again on its next run" in row["body"]
        _add_work(ctx, date(2026, 1, 10))
        assert len(self._scheduled(ctx, date(2026, 1, 11))[0]) == 1

    def test_a_dry_run_settles_nothing(self, setup):
        _config, ctx = setup
        self._scheduled(ctx, date(2026, 1, 10), "--dry-run")
        assert self._state(ctx) is None

    def test_work_whose_service_is_missing_leaves_the_month_open(self, setup):
        _config, ctx = setup
        _add_work(ctx, date(2026, 1, 5))
        cfg = config_store.load_invoicing(ctx.db_path)
        assert config_store.delete_service(ctx.db_path, "dev")
        assert self._scheduled(ctx, date(2026, 1, 10))[0] == []
        config_store.save_invoicing(ctx.db_path, cfg)
        assert len(self._scheduled(ctx, date(2026, 1, 11))[0]) == 1

    def test_a_voided_free_amount_line_does_not_hold_the_month_open(self, setup):
        _config, ctx = setup
        with patch("istota.money.core.invoicing.generate_invoice_pdf"):
            created = _run(ctx, "invoice", "create", "acme", "--item", "Licence 100")
        assert created.exit_code == 0, created.output
        assert _run(ctx, "invoice", "void", "INV-000001").exit_code == 0
        assert self._scheduled(ctx, date(2026, 2, 10))[0] == []
        _add_work(ctx, date(2026, 2, 20))
        assert self._scheduled(ctx, date(2026, 2, 21))[0] == []
        assert len(self._scheduled(ctx, date(2026, 3, 10))[0]) == 1

    def test_work_logged_while_the_run_looks_leaves_the_month_open(self, setup):
        _config, ctx = setup

        def generate(**kwargs):
            _add_work(ctx, date(2026, 1, 10))
            return []

        with patch("istota.money.core.invoicing.generate_invoices_for_period",
                   side_effect=generate):
            self._scheduled(ctx, date(2026, 1, 10))
        assert len(self._scheduled(ctx, date(2026, 1, 11))[0]) == 1

    def test_a_later_day_set_afterwards_is_still_to_come(self, setup):
        _config, ctx = setup
        self._scheduled(ctx, date(2026, 1, 10))
        _add_work(ctx, date(2026, 1, 12))
        _set_day(ctx, 20)
        assert self._scheduled(ctx, date(2026, 1, 13))[0] == []
        assert len(self._scheduled(ctx, date(2026, 1, 20))[0]) == 1
        assert self._scheduled(ctx, date(2026, 1, 21))[0] == []

    def test_an_earlier_day_or_a_schedule_set_again_opens_nothing(self, setup):
        _config, ctx = setup
        self._scheduled(ctx, date(2026, 1, 10))
        _add_work(ctx, date(2026, 1, 12))
        _set_day(ctx, 5, schedule="on-demand")
        assert self._scheduled(ctx, date(2026, 1, 13))[0] == []
        _set_day(ctx, 5, schedule="monthly")
        assert self._scheduled(ctx, date(2026, 1, 14))[0] == []
        assert len(self._scheduled(ctx, date(2026, 2, 5))[0]) == 1

    def test_an_invoice_by_hand_is_not_held_back(self, setup):
        _config, ctx = setup
        self._scheduled(ctx, date(2026, 1, 10))
        _add_work(ctx, date(2026, 1, 12))
        with patch("istota.money.core.invoicing.generate_invoice_pdf"):
            result = _run(ctx, "invoice", "generate", "-c", "acme")
        assert result.exit_code == 0, result.output
        assert "INV-000001" in result.output

    def test_reminders_follow_the_settled_month(self, setup):
        _config, ctx = setup
        _set_day(ctx, 10, reminder_days=25)
        self._scheduled(ctx, date(2026, 1, 10))
        _add_work(ctx, date(2026, 1, 12))

        def reminders(day):
            with db.get_db(ctx.db_path) as conn:
                conn.execute("UPDATE invoice_schedule_state SET last_reminder_at = NULL")
                return [(r.generates_on, r.entry_count) for r in reminders_due(
                    config_store.load_invoicing(ctx.db_path), conn, ctx.data_dir, day)]

        assert reminders(date(2026, 1, 16)) == [(date(2026, 2, 10), 1)]
        # The day moved to one still to come: that one is reminded of instead.
        _set_day(ctx, 20)
        assert reminders(date(2026, 1, 16)) == [(date(2026, 1, 20), 1)]
