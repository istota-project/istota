"""ISSUE-1396: the income an invoice's payment books is booked once, and undone with it."""

import json
import sqlite3
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.money import db, work
from istota.money.account_rename import rename_account
from istota.money.core.edit import edit_transaction
from istota.money.routes import get_user_config, require_auth, router, verify_origin
from tests.money.test_cli import _invoke, invoicing_ctx  # noqa: F401  (fixture)

OPENS = (
    'option "operating_currency" "USD"\n'
    "2020-01-01 open Assets:Bank:Checking\n"
    "2020-01-01 open Income:Dev\n"
    "2020-01-01 open Expenses:Fees\n"
)
TODAY = date.today()
NUMBER = "INV-000001"
MARK = f'"Payment for {NUMBER}"'


@pytest.fixture
def world(tmp_path, invoicing_ctx):  # noqa: F811
    ledger = invoicing_ctx.ledgers[0]["path"]
    ledger.write_text(OPENS)
    runner = CliRunner()

    def call(*args, ok=True):
        result = _invoke(runner, ["invoice", *args], tmp_path=tmp_path, obj=invoicing_ctx)
        assert result.exit_code == (0 if ok else 1), result.output
        return json.loads(result.output)

    with patch("istota.money.core.invoicing.generate_invoice_pdf"):
        call("create", "acme", "-s", "dev", "-q", "8")
    return invoicing_ctx, ledger, call


def _pay(call, day=TODAY, *extra, ok=True):
    return call("paid", NUMBER, "-d", day.isoformat(), "-b", "Assets:Bank:Checking", *extra, ok=ok)


def _status(ctx):
    return work.get_invoice(ctx.data_dir, NUMBER).status


def _forget(ctx):
    """The row as a release before this one left it: paid, with no booking remembered."""
    with db.get_db(ctx.db_path) as conn:
        conn.execute("UPDATE invoices SET payment_booking = '{}'")


def _web(ctx):
    app = FastAPI()
    app.include_router(router, prefix="/money")
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_config] = lambda: ctx
    app.dependency_overrides[verify_origin] = lambda: None
    return TestClient(app)


def _undo_by(how, ctx, call):
    """Undo the payment through one of the four ways in; answer the booking part."""
    if how == "unpaid":
        return call("unpaid", NUMBER)["booking"]
    if how == "void":
        return call("void", NUMBER, "--force")["booking"]
    if how == "web-pending":
        resp = _web(ctx).post(f"/money/invoices/{NUMBER}/mark-pending", json={})
    else:
        resp = _web(ctx).post(f"/money/invoices/{NUMBER}/void", json={"force": True})
    assert resp.status_code == 200, resp.text
    return resp.json()["booking"]


WAYS = ["unpaid", "void", "web-pending", "web-void"]


def test_unpaid_then_paid_with_the_right_date_books_the_income_once(world):
    ctx, ledger, call = world
    first = _pay(call)
    assert first["booking"]["status"] == "posted"
    out = call("unpaid", NUMBER)
    assert out["booking"]["status"] == "removed"
    assert out["booking"]["id"] == first["booking"]["id"]
    assert ledger.read_text() == OPENS

    second = _pay(call, TODAY - timedelta(days=1))
    assert second["booking"]["status"] == "posted"
    assert ledger.read_text().count(MARK) == 1
    assert (TODAY - timedelta(days=1)).isoformat() in ledger.read_text()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("how", WAYS)
def test_every_way_of_undoing_a_payment_removes_its_booking(world, how, legacy):
    ctx, ledger, call = world
    _pay(call)
    if legacy:
        _forget(ctx)
    booking = _undo_by(how, ctx, call)
    assert booking["status"] == "removed", booking
    assert ledger.read_text() == OPENS
    assert _status(ctx) == ("voided" if "void" in how else "open")


def _edited(ctx, ledger):
    ident = json.loads(_stored(ctx))["id"]
    assert edit_transaction(ledger, ident, new_payee="Acme Inc")["status"] == "ok"


def _split_by_hand(ctx, ledger):
    ledger.write_text(ledger.read_text().replace(
        "  Income:Dev  -1200.00 USD", "  Income:Dev  -1190.00 USD\n  Expenses:Fees  -10.00 USD",
    ))


def _tagged(ctx, ledger):
    ledger.write_text(ledger.read_text().replace(MARK, f"{MARK} #reconciled"))


def _balance_asserted(ctx, ledger):
    tomorrow = (TODAY + timedelta(days=1)).isoformat()
    ledger.write_text(ledger.read_text() + f"\n{tomorrow} balance Assets:Bank:Checking 1200.00 USD\n")


def _reversed(ctx, ledger):
    ledger.write_text(ledger.read_text() + (
        f'\n{TODAY} * "Acme Corp" "Reverse {NUMBER}"\n'
        "  Income:Dev  1200.00 USD\n  Assets:Bank:Checking\n"
    ))


def _stored(ctx):
    with db.get_db(ctx.db_path) as conn:
        return conn.execute("SELECT payment_booking FROM invoices").fetchone()[0]


@pytest.mark.parametrize("change, reason", [
    (_edited, "changed after"),
    (_split_by_hand, "changed after"),
    (_tagged, "changed after"),
    (_balance_asserted, "does not check without it"),
    (_reversed, "takes the income back"),
])
@pytest.mark.parametrize("how", ["unpaid", "web-void"])
def test_a_booking_that_changed_or_is_relied_on_is_left_and_named(world, change, reason, how):
    ctx, ledger, call = world
    ident = _pay(call)["booking"]["id"]
    change(ctx, ledger)
    before = ledger.read_text()
    booking = _undo_by(how, ctx, call)
    assert booking["status"] == "kept"
    assert reason in booking["message"]
    assert ident in booking["message"]
    assert ledger.read_text() == before


def test_paid_links_to_a_booking_left_standing(world):
    ctx, ledger, call = world
    ident = _pay(call)["booking"]["id"]
    _edited(ctx, ledger)
    call("unpaid", NUMBER)
    before = ledger.read_text()

    out = _pay(call, TODAY - timedelta(days=1))
    assert (out["status"], out["booking"]["status"], out["booking"]["id"]) == ("ok", "linked", ident)
    assert "edit-transaction" in out["booking"]["message"]
    assert ledger.read_text() == before
    assert _status(ctx) == "paid"


def test_paid_refuses_beside_a_reversal(world):
    ctx, ledger, call = world
    _pay(call)
    _reversed(ctx, ledger)
    call("unpaid", NUMBER)
    before = ledger.read_text()
    out = _pay(call, ok=False)
    assert "may exist" in out["error"]
    assert len(out["bookings"]) == 2
    assert (_status(ctx), ledger.read_text()) == ("open", before)


def test_a_booking_deleted_by_hand_is_posted_again(world):
    ctx, ledger, call = world
    _pay(call)
    ledger.write_text(OPENS)
    assert call("unpaid", NUMBER)["booking"]["status"] == "none"
    assert _pay(call)["booking"]["status"] == "posted"


def test_an_earlier_year_is_left_unless_it_was_booked_today(world):
    ctx, ledger, call = world
    last_year = date(TODAY.year - 1, 12, 30)
    # A mistyped year, corrected at once, is not a filed one.
    _pay(call, last_year)
    assert call("unpaid", NUMBER)["booking"]["status"] == "removed"

    _pay(call, last_year)
    with db.get_db(ctx.db_path) as conn:
        conn.execute(
            "UPDATE invoices SET payment_booking = json_set(payment_booking, '$.booked_on', ?)",
            (last_year.isoformat(),),
        )
    out = call("unpaid", NUMBER)["booking"]
    assert out["status"] == "kept"
    assert "may already be filed" in out["message"]
    assert ledger.read_text().count(MARK) == 1


class TestPaidBeforeBookingsWereRemembered:
    def test_an_open_invoice_with_its_old_booking_is_linked(self, world):
        """Paid, then marked unpaid, on the release that left the posting."""
        ctx, ledger, call = world
        _pay(call)
        work.mark_unpaid(ctx.data_dir, NUMBER)
        _forget(ctx)
        before = ledger.read_text()
        assert _pay(call)["booking"]["status"] == "linked"
        assert ledger.read_text() == before
        assert call("unpaid", NUMBER)["booking"]["status"] == "removed"

    def test_two_old_bookings_are_named_and_neither_is_removed(self, world):
        ctx, ledger, call = world
        _pay(call)
        entry = ledger.read_text()[len(OPENS):]
        ledger.write_text(ledger.read_text() + entry.replace('id: "', 'id: "b'))
        _forget(ctx)
        before = ledger.read_text()
        out = call("unpaid", NUMBER)["booking"]
        assert (out["status"], len(out["bookings"])) == ("kept", 2)
        again = _pay(call, ok=False)
        assert "may exist" in again["error"]
        assert ledger.read_text() == before

    @pytest.mark.parametrize("narration", [f"Payment for {NUMBER}", f"Wire {NUMBER} thanks"])
    def test_an_entry_paid_did_not_write_is_only_named(self, world, narration):
        ctx, ledger, call = world
        ledger.write_text(OPENS + (
            f'\n{TODAY} * "Acme Corp" "{narration}"\n  id: "by-hand"\n'
            "  Assets:Bank:Checking  1200.00 USD\n  Income:Dev\n"
        ))
        before = ledger.read_text()
        refused = _pay(call, ok=False)
        assert "by-hand" in refused["error"]
        assert _status(ctx) == "open"

        assert _pay(call, TODAY, "--no-post")["no_post"] is True
        out = call("unpaid", NUMBER)["booking"]
        assert out["status"] == "kept"
        assert "by-hand" in out["message"]
        assert ledger.read_text() == before

    def test_another_invoice_or_an_expense_is_not_an_earlier_booking(self, world):
        ctx, ledger, call = world
        ledger.write_text(OPENS + (
            f'\n{TODAY} * "Acme Corp" "Payment for INV-0000012"\n'
            "  Assets:Bank:Checking  5.00 USD\n  Income:Dev\n"
            f'\n{TODAY} * "Bank" "Wire fee {NUMBER}"\n'
            "  Expenses:Fees  5.00 USD\n  Assets:Bank:Checking\n"
        ))
        assert _pay(call)["booking"]["status"] == "posted"


def test_no_post_and_repeated_calls_book_and_remove_nothing(world):
    ctx, ledger, call = world
    out = _pay(call, TODAY, "--no-post")
    assert (out["no_post"], out["booking"]["status"]) == (True, "not_posted")
    assert "already paid" in _pay(call, ok=False)["error"]
    assert call("unpaid", NUMBER)["booking"]["status"] == "none"
    assert "not marked paid" in call("unpaid", NUMBER, ok=False)["error"]
    assert ledger.read_text() == OPENS


def test_unpaid_again_removes_a_booking_the_first_call_left(world):
    ctx, ledger, call = world
    _pay(call)
    posted = ledger.read_text()
    _balance_asserted(ctx, ledger)
    assert call("unpaid", NUMBER)["booking"]["status"] == "kept"
    ledger.write_text(posted)
    out = call("unpaid", NUMBER)
    assert (out["entries_cleared"], out["booking"]["status"]) == (0, "removed")
    assert ledger.read_text() == OPENS


def test_a_refused_void_leaves_the_booking(world):
    ctx, ledger, call = world
    _pay(call)
    before = ledger.read_text()
    call("void", NUMBER, ok=False)
    call("void", NUMBER, "--force", "--replaced-by", "INV-000099", ok=False)
    assert (_status(ctx), ledger.read_text()) == ("paid", before)


def test_an_account_rename_still_lets_the_booking_be_undone(world):
    ctx, ledger, call = world
    _pay(call)
    rename_account(ctx.db_path, ctx.ledgers, "default", "Income:Dev", "Income:Consulting")
    assert "Income:Consulting  -1200.00 USD" in ledger.read_text()
    assert call("unpaid", NUMBER)["booking"]["status"] == "removed"
    assert MARK not in ledger.read_text()


def test_a_ledger_that_includes_the_booking_s_file_does_not_make_it_ambiguous(world):
    ctx, ledger, call = world
    second = ledger.with_name("second.beancount")
    second.write_text(f'include "{ledger.name}"\n')
    ctx.ledgers.append({"name": "second", "path": second})
    _pay(call)
    assert call("unpaid", NUMBER)["booking"]["status"] == "removed"
    assert ledger.read_text() == OPENS


def test_a_busy_ledger_undoes_nothing(world):
    from istota.money.core import edit

    ctx, ledger, call = world
    _pay(call)
    before = ledger.read_text()
    with patch.object(edit, "_ledger_lock", side_effect=edit.LedgerLocked("ledger is busy")):
        out = call("unpaid", NUMBER, ok=False)
    assert "busy" in out["error"]
    assert (_status(ctx), ledger.read_text()) == ("paid", before)


class TestReviewed:
    """What the review of ISSUE-1396 found."""

    def test_a_total_changed_since_the_booking_is_not_linked_to_it(self, world):
        ctx, ledger, call = world
        _pay(call)
        _balance_asserted(ctx, ledger)
        assert call("unpaid", NUMBER)["booking"]["status"] == "kept"
        with db.get_db(ctx.db_path) as conn:
            conn.execute("UPDATE invoices SET total = 1500")
        before = ledger.read_text()
        out = _pay(call, ok=False)
        assert "$1,200.00" in out["error"] and "$1,500.00" in out["error"]
        assert (_status(ctx), ledger.read_text()) == ("open", before)

    def test_a_correction_with_a_negative_total_is_undone_and_booked_again(self, world, tmp_path):
        ctx, ledger, call = world
        ledger.write_text(OPENS + "2020-01-01 open Income:Services\n")
        before = ledger.read_text()
        with patch("istota.money.core.invoicing.generate_invoice_pdf"):
            number = call("create", "acme", "--item", "Correction -300")["invoice_number"]
        pay = ("paid", number, "-d", TODAY.isoformat(), "-b", "Assets:Bank:Checking")
        assert call(*pay)["booking"]["status"] == "posted"
        assert call("unpaid", number)["booking"]["status"] == "removed"
        assert ledger.read_text() == before
        assert call(*pay)["booking"]["status"] == "posted"
        ledger.write_text(ledger.read_text() + (
            f'\n{TODAY} * "Acme Corp" "Reverse {number}"\n'
            "  Income:Services  -300.00 USD\n  Assets:Bank:Checking\n"
        ))
        assert "takes the income back" in call("unpaid", number)["booking"]["message"]

    @pytest.mark.parametrize("change", [
        _edited,
        _balance_asserted,
        lambda ctx, ledger: ledger.write_text(ledger.read_text().replace(
            "Checking  1100.00 USD", "Checking  4400.00 PLN @@ 1100.00 USD")),
    ])
    def test_a_standing_booking_with_a_credit_line_or_another_bank_currency_is_linked(
        self, world, change,
    ):
        """What the entry books is its income, not the sum of its positive legs."""
        ctx, ledger, call = world
        ledger.write_text(OPENS + "2020-01-01 open Income:Services\n")
        with patch("istota.money.core.invoicing.generate_invoice_pdf"):
            number = call("create", "acme", "-s", "dev", "-q", "8", "--item", "Credit -100")[
                "invoice_number"]
        pay = ("paid", number, "-d", TODAY.isoformat(), "-b", "Assets:Bank:Checking")
        assert call(*pay)["booking"]["status"] == "posted"
        with db.get_db(ctx.db_path) as conn:  # the helpers read the first row
            conn.execute("UPDATE invoices SET payment_booking = (SELECT payment_booking FROM "
                         "invoices WHERE number = ?) WHERE number = ?", (number, NUMBER))
        if change is _balance_asserted:
            tomorrow = (TODAY + timedelta(days=1)).isoformat()
            ledger.write_text(
                ledger.read_text() + f"\n{tomorrow} balance Assets:Bank:Checking 1100.00 USD\n")
        else:
            change(ctx, ledger)
        assert call("unpaid", number)["booking"]["status"] == "kept"
        booking = call(*pay)["booking"]
        assert (booking["status"], booking["amount"], booking["currency"]) == (
            "linked", 1100.0, "USD")

    def test_a_number_without_a_letter_still_finds_a_credit_of_another_amount(self, world):
        ctx, ledger, call = world
        with sqlite3.connect(ctx.db_path) as conn:  # a plain connection enforces no foreign key
            conn.execute("UPDATE invoices SET number = '2026/0001'")
            conn.execute("UPDATE invoice_lines SET invoice_number = '2026/0001'")
        ledger.write_text(OPENS + (
            f'\n{TODAY} * "Acme Corp" "Transfer 2026/0001"\n'
            "  Assets:Bank:Checking  1185.00 USD\n  Income:Dev\n"
        ))
        out = call("paid", "2026/0001", "-d", TODAY.isoformat(), "-b", "Assets:Bank:Checking",
                   ok=False)
        assert "Transfer 2026/0001" in out["error"] and "add-transaction" in out["error"]

    @pytest.mark.parametrize("damage", ["syntax", "gone", "not-listed"])
    def test_a_booking_that_cannot_be_looked_for_stays_remembered(self, world, damage):
        ctx, ledger, call = world
        _pay(call)
        good = ledger.read_text()
        listed = list(ctx.ledgers)
        if damage == "syntax":
            ledger.write_text(good.replace("  Income:Dev  -1200.00", "  oops Income:Dev  -1200.00"))
        elif damage == "gone":
            ledger.unlink()
        else:
            ctx.ledgers.clear()
        out = call("unpaid", NUMBER)["booking"]
        assert out["status"] == "unknown", out
        assert _stored(ctx) != "{}"

        ledger.write_text(good)
        ctx.ledgers[:] = listed
        assert call("unpaid", NUMBER)["booking"]["status"] == "removed"
        assert ledger.read_text() == OPENS
