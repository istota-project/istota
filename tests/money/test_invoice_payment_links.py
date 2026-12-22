"""ISSUE-1285: matching from the ledger, and linking a credit to an invoice by hand.

Driven through the real ``sync-monarch`` / ``invoice`` commands with only the
Monarch fetch stubbed, and through the money router for the web half.
"""

import json
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.money import db, work
from istota.money.routes import get_user_config, require_auth, router, verify_origin
from tests.money.test_cli import TestSyncMonarchInvoiceMatching as SyncFixtures, _invoke


@pytest.fixture
def world(tmp_path):
    helper = SyncFixtures()
    ctx = helper._ctx(tmp_path)
    runner = CliRunner()

    def call(*args, ok=True):
        result = _invoke(runner, list(args), tmp_path=tmp_path, obj=ctx)
        assert result.exit_code == (0 if ok else 1), result.output
        return json.loads(result.output)

    def create(qty=8):
        with patch("istota.money.core.invoicing.generate_invoice_pdf"):
            return call("invoice", "create", "acme", "-s", "dev", "-q", str(qty))

    def sync(*credits, match=True):
        args = [] if match else ["--no-match-invoices"]
        return helper._sync(runner, tmp_path, ctx, list(credits), extra_args=args)

    return ctx, helper, call, create, sync


def _paid_date(ctx, number):
    return work.get_entries_for_invoice(ctx.data_dir, number)[0].paid_date


def _matches(ctx):
    with db.get_db(ctx.db_path) as conn:
        return db.list_payment_matches(conn)


def test_a_credit_from_a_run_without_matching_is_settled_by_the_next_sync(world):
    ctx, helper, call, create, sync = world
    create()
    sync(helper._credit(1200), match=False)
    assert _paid_date(ctx, "INV-000001") is None

    out = sync()
    assert [m["invoice_number"] for m in out["profiles"][0]["invoice_matching"]["matched"]] \
        == ["INV-000001"]
    assert _paid_date(ctx, "INV-000001") == date.today()
    row = _matches(ctx)[0]
    assert (row["status"], row["decided_by"], row["invoice_number"]) == ("settled", "auto", "INV-000001")


def test_a_credit_booked_before_its_invoice_is_settled_when_the_invoice_is_issued(world):
    ctx, helper, call, create, sync = world
    sync(helper._credit(1200))
    ledger = (ctx.data_dir / "main.beancount").read_text()

    out = create()
    assert out["invoice_matching"]["matched"][0]["invoice_number"] == "INV-000001"
    assert _paid_date(ctx, "INV-000001") == date.today()
    assert (ctx.data_dir / "main.beancount").read_text() == ledger


def test_an_earlier_credit_before_every_invoice_is_left_alone(world):
    """Years of old credits must not each open a review against a new invoice."""
    ctx, helper, call, create, sync = world
    sync(helper._credit(1200, days_after=-3), match=False)
    out = create()
    assert "invoice_matching" not in out
    assert _matches(ctx) == []


def test_a_credit_on_the_date_of_an_invoice_paid_by_hand_is_not_taken(world):
    """A fixed retainer paid by hand last month must not settle this month's."""
    ctx, helper, call, create, sync = world
    create()
    create()
    sync(helper._credit(1200), match=False)
    call("invoice", "paid", "INV-000001", "--date", date.today().isoformat(), "--no-post")

    sync()
    assert _paid_date(ctx, "INV-000002") is None
    assert _matches(ctx) == []


def test_link_by_hand_then_unpay_frees_the_credit_for_another_link(world):
    ctx, helper, call, create, sync = world
    create()
    sync(helper._credit(1200, days_after=1), match=False)
    ledger = (ctx.data_dir / "main.beancount").read_text()

    listed = call("invoice", "match", "INV-000001")["candidates"]
    assert len(listed) == 1 and listed[0]["fits"] is True
    ident = listed[0]["ledger_txn_id"]

    call("invoice", "match", "INV-000001", ident)
    assert _paid_date(ctx, "INV-000001") == date.today() + timedelta(days=1)
    row = _matches(ctx)[0]
    assert (row["status"], row["decided_by"], row["ledger_txn_id"]) == ("settled", "user", ident)
    assert (ctx.data_dir / "main.beancount").read_text() == ledger
    assert call("invoice", "match", "INV-000001", ident, ok=False)["error"] \
        == "Invoice INV-000001 is not open, so no payment can be linked to it"

    call("invoice", "unpaid", "INV-000001")
    assert _matches(ctx)[0]["status"] == "reverted"
    # Automatic matching does not take back a credit the user unpaid.
    sync()
    assert _paid_date(ctx, "INV-000001") is None
    assert [m["ledger_txn_id"] for m in call("invoice", "match", "INV-000001")["candidates"]] \
        == [ident]
    call("invoice", "match", "INV-000001", ident)
    assert _matches(ctx)[0]["status"] == "settled"


def test_link_refuses_a_partial_payment_and_a_credit_that_paid_another_invoice(world):
    ctx, helper, call, create, sync = world
    create()
    create(qty=4)
    sync(helper._credit(999), helper._credit(600, payee="Second"), match=False)
    by_amount = {c["amount"]: c for c in call("invoice", "match", "INV-000001")["candidates"]}
    assert by_amount[999.0]["fits"] is False

    error = call("invoice", "match", "INV-000001", by_amount[999.0]["ledger_txn_id"], ok=False)
    assert "Partial payments" in error["error"]
    assert error["error"].startswith("The credit is $999.00 and INV-000001 is $1,200.00.")
    assert _paid_date(ctx, "INV-000001") is None
    assert _matches(ctx) == []

    sync()  # the 600 credit settles INV-000002 automatically
    assert _paid_date(ctx, "INV-000002") == date.today()
    second = next(m for m in _matches(ctx) if m["invoice_number"] == "INV-000002")
    error = call("invoice", "match", "INV-000001", second["ledger_txn_id"], ok=False)
    assert error["error"] == "This credit already paid INV-000002"
    assert call("invoice", "match", "INV-000001", "f" * 32, ok=False)["error"].startswith(
        "Transaction "
    )


def test_a_link_settles_a_credit_waiting_in_review(world):
    ctx, helper, call, create, sync = world
    create()
    create()
    sync(helper._credit(1200))
    review = _matches(ctx)[0]
    assert review["status"] == "review"
    call("invoice", "match", "INV-000002", review["ledger_txn_id"])
    row = _matches(ctx)[0]
    assert (row["status"], row["invoice_number"], row["decided_by"]) == ("settled", "INV-000002", "user")
    assert _paid_date(ctx, "INV-000001") is None


def _client(ctx):
    app = FastAPI()
    app.include_router(router, prefix="/money")
    user_ctx = ctx.users["default"]
    app.dependency_overrides[require_auth] = lambda: {"username": "default"}
    app.dependency_overrides[get_user_config] = lambda: user_ctx
    app.dependency_overrides[verify_origin] = lambda: None
    return TestClient(app)


def test_web_link_from_either_side_and_the_link_shows_on_both(world):
    ctx, helper, call, create, sync = world
    create()
    sync(helper._credit(1200), match=False)
    web = _client(ctx)

    answer = web.get("/money/invoices/INV-000001/payment-candidates").json()
    candidates = answer["candidates"]
    ident = candidates[0]["ledger_txn_id"]
    # The invoice's currency, and each credit's own, for the page to format.
    assert answer["currency"] == "USD"
    assert [c["currency"] for c in candidates] == ["USD"]
    from_txn = web.get(f"/money/transactions/{ident}/invoice-candidates").json()
    assert [i["invoice_number"] for i in from_txn["invoices"]] == ["INV-000001"]
    assert [i["currency"] for i in from_txn["invoices"]] == ["USD"]
    assert from_txn["credit"]["currency"] == "USD"
    assert from_txn["paid_invoice"] is None

    linked = web.post("/money/invoices/INV-000001/match", json={"ledger_txn_id": ident})
    assert linked.status_code == 200, linked.text
    assert web.post("/money/invoices/INV-000001/match",
                    json={"ledger_txn_id": ident}).status_code == 409

    invoice = next(i for i in web.get("/money/invoices?show_all=true").json()["invoices"]
                   if i["invoice_number"] == "INV-000001")
    assert invoice["payment"]["ledger_txn_id"] == ident
    assert invoice["payment"]["decided_by"] == "user"
    assert web.get(f"/money/transactions/{ident}/invoice-candidates").json()["paid_invoice"] \
        == "INV-000001"
    rows = web.get("/money/transactions").json()["transactions"]
    assert {row["paid_invoice"] for row in rows if row.get("id") == ident} == {"INV-000001"}


def test_web_detection_switched_on_matches_credits_already_in_the_ledger(world):
    ctx, helper, call, create, sync = world
    create()
    with db.get_db(ctx.db_path) as conn:
        conn.execute("UPDATE invoicing_companies SET payment_detection_enabled = 0")
    sync(helper._credit(1200))
    assert _paid_date(ctx, "INV-000001") is None

    web = _client(ctx)
    key = web.get("/money/business-settings").json()["entities"][0]["key"]
    saved = web.put(f"/money/config/companies/{key}", json={"payment_detection_enabled": True})
    assert saved.status_code == 200, saved.text
    assert saved.json()["invoice_matching"]["matched"][0]["invoice_number"] == "INV-000001"
    assert _paid_date(ctx, "INV-000001") == date.today()


@pytest.mark.parametrize("credit_day,paid_day", [(1, 0), (0, 3)])
def test_a_hand_paid_invoice_claims_its_credit_on_a_different_day(world, credit_day, paid_day):
    """Mark paid stamps today; the credit arrived on another day. Switching
    detection on afterwards must not let that credit settle the other invoice."""
    ctx, helper, call, create, sync = world
    create()
    create()
    with db.get_db(ctx.db_path) as conn:
        conn.execute("UPDATE invoicing_companies SET payment_detection_enabled = 0")
    sync(helper._credit(1200, days_after=credit_day))
    paid_on = (date.today() + timedelta(days=paid_day)).isoformat()
    call("invoice", "paid", "INV-000002", "--date", paid_on, "--no-post")

    web = _client(ctx)
    key = web.get("/money/business-settings").json()["entities"][0]["key"]
    assert web.put(f"/money/config/companies/{key}",
                   json={"payment_detection_enabled": True}).status_code == 200
    assert _paid_date(ctx, "INV-000001") is None
    assert _matches(ctx) == []
    listed = call("invoice", "match", "INV-000001")["candidates"]
    assert [c["may_have_paid"] for c in listed] == ["INV-000002"]


def test_relinking_records_what_the_credit_was_before(world):
    ctx, helper, call, create, sync = world
    create()
    sync(helper._credit(1200), match=False)
    ident = call("invoice", "match", "INV-000001")["candidates"][0]["ledger_txn_id"]
    call("invoice", "match", "INV-000001", ident)
    call("invoice", "unpaid", "INV-000001")
    call("invoice", "match", "INV-000001", ident)
    row = _matches(ctx)[0]
    assert row["status"] == "settled"
    assert row["reason"] == "linked by hand; was reverted for INV-000001"


def test_a_link_that_stamps_nothing_puts_the_credit_back(world):
    ctx, helper, call, create, sync = world
    create()
    sync(helper._credit(1200), match=False)
    ident = call("invoice", "match", "INV-000001")["candidates"][0]["ledger_txn_id"]
    with patch("istota.money.invoice_review.settle_payment_review",
               side_effect=ValueError("Invoice is no longer wholly unpaid and eligible")):
        call("invoice", "match", "INV-000001", ident, ok=False)
    assert _matches(ctx) == []
    call("invoice", "match", "INV-000001", ident)
    assert _paid_date(ctx, "INV-000001") == date.today()


def _hand_credit(ctx, ident, amount, currency):
    """A credit typed into the ledger by hand, in any currency."""
    ledger = ctx.data_dir / "main.beancount"
    ledger.write_text(ledger.read_text() + (
        f'\n{date.today().isoformat()} * "Acme Corp" "Transfer"\n'
        f'  id: "{ident}"\n'
        f"  Assets:Bank:Checking  {amount:.2f} {currency}\n"
        f"  Income:Consulting  -{amount:.2f} {currency}\n"
    ))


@pytest.mark.parametrize("currency, matched", [("USD", True), ("EUR", False)])
def test_a_credit_in_another_currency_never_pays_an_invoice(world, currency, matched):
    ctx, helper, call, create, sync = world
    _hand_credit(ctx, "hand-credit", 1200, currency)

    out = create()

    assert ("invoice_matching" in out) is matched
    assert (_paid_date(ctx, "INV-000001") is not None) is matched
    if matched:
        return
    assert _matches(ctx) == []
    assert call("invoice", "match", "INV-000001")["candidates"] == []
    error = call("invoice", "match", "INV-000001", "hand-credit", ok=False)["error"]
    assert error == "The credit is in EUR and INV-000001 is in USD"
    web = _client(ctx)
    answer = web.get("/money/transactions/hand-credit/invoice-candidates").json()
    assert answer["invoices"] == []


def test_a_booking_unpaid_left_standing_does_not_pay_the_invoice_again(world):
    """ISSUE-1396: the entry `invoice paid` booked is not a bank credit."""
    from istota.money.core.edit import edit_transaction
    from istota.money.invoice_payment import remembered_bookings

    ctx, helper, call, create, sync = world
    create()
    # Income the entity's detection watches, so the entry would fit as a credit.
    with db.get_db(ctx.db_path) as conn:
        conn.execute("UPDATE invoices SET income_lines = ?",
                     (json.dumps({"Income:Consulting": 1200.0}),))
    out = call("invoice", "paid", "INV-000001", "--date", date.today().isoformat())
    assert out["booking"]["status"] == "posted", out
    with db.get_db(ctx.db_path) as conn:
        ident = next(iter(remembered_bookings(conn)))
    assert edit_transaction(ctx.ledgers[0]["path"], ident, new_payee="Acme")["status"] == "ok"
    assert call("invoice", "unpaid", "INV-000001")["booking"]["status"] == "kept"

    sync()
    assert _paid_date(ctx, "INV-000001") is None
    assert _matches(ctx) == []
