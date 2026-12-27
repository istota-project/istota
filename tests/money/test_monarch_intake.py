"""The store sync: Monarch into the transaction store, for a switched user.

The Monarch fetch is the one seam stubbed; everything behind it is a real
`money.db` with the shipped seeds and real ledger files checked with
bean-check. Payloads are shaped like the vendored GraphQL query's rows, with
invented ids, merchants and figures.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota.money import config_store, intake_ops, monarch_intake
from istota.money._vendor.monarch_client import MonarchAuthError
from istota.money.core.transactions import sync_all_profiles
from istota.money.db import get_db, init_db

FETCH = "istota.money.core.transactions.fetch_monarch_transactions"
QUEUE = "istota.money.classify_requests.queue_classification"
MONARCH = "monarch-api"
CARD_ID = "160000000000000101"
OTHER_CARD_ID = "160000000000000202"
HOUSEHOLD_CONTRA = "Liabilities:Example:Everyday"
BUSINESS_CONTRA = "Equity:Owner-Contributions"
LEDGER_TEXT = 'option "title" "{name}"\noption "operating_currency" "USD"\n'


def days_ago(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()


def payload(
    txn_id, *, when=None, amount=-4.5, merchant="Riverside Coffee",
    statement="RIVERSIDE COFFEE 0042", category="Coffee Shops", account_id=CARD_ID,
    account_name="Everyday Card", notes="", tags=(), pending=False,
):
    return {
        "id": txn_id, "date": when or days_ago(5), "amount": amount, "pending": pending,
        "merchant": {"name": merchant}, "plaidName": statement,
        "category": {"name": category},
        "account": {"id": account_id, "displayName": account_name},
        "notes": notes, "tags": [{"name": tag} for tag in tags],
    }


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "money.db"
    config_store.init_db(path)
    init_db(path)
    return path


def ledgers(db_path, names=("Household", "Studio")):
    folder = db_path.parent / "ledgers"
    folder.mkdir(exist_ok=True)
    out = []
    for name in names:
        path = folder / f"{name.lower()}.beancount"
        if not path.exists():
            path.write_text(LEDGER_TEXT.format(name=name))
        out.append({"name": name, "path": path})
    return out


def make_ctx(db_path, **fields):
    base = {
        "db_path": db_path, "ledgers": ledgers(db_path), "secrets": None,
        "framework_config": None, "active_user": "alice",
    }
    base.update(fields)
    return SimpleNamespace(**base)


def store_mode(db_path):
    with get_db(db_path) as conn:
        conn.execute(
            "INSERT INTO monarch_settings(key, value) VALUES ('intake_mode', '\"store\"')"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )


def map_card(db_path, account_id=CARD_ID, contra=HOUSEHOLD_CONTRA):
    return config_store.create_import_account(
        db_path, source=MONARCH, source_account=account_id, label="Everyday Card",
        ledgers={"household": contra},
    )


def sync(ctx, payloads, **kwargs):
    with patch(FETCH) as fetch:
        fetch.return_value = payloads
        return monarch_intake.sync_to_store(ctx, **kwargs)


def stored(db_path):
    with get_db(db_path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM money_transactions ORDER BY id")]


def ledger_entries(path):
    from beancount.core.data import Transaction

    from istota.money.core.bean_guard import load_ledger

    entries, errors, _ = load_ledger(path)
    assert errors == []
    return [e for e in entries if isinstance(e, Transaction)]


def add_profile(db_path, name="default", ledger="household"):
    with get_db(db_path) as conn:
        conn.execute(
            "INSERT INTO monarch_profiles(name, ledger) VALUES (?, ?)", (name, ledger),
        )


class TestIntakeMode:
    def test_a_fresh_database_starts_in_store(self, db_path):
        assert config_store.monarch_intake_mode(db_path) == "store"

    def test_reads_store(self, db_path):
        store_mode(db_path)
        add_profile(db_path)
        assert config_store.monarch_intake_mode(db_path) == "store"

    def test_a_profile_keeps_the_legacy_sync(self, db_path):
        add_profile(db_path)
        assert config_store.monarch_intake_mode(db_path) == "profiles"

    def test_a_legacy_booking_keeps_the_legacy_sync(self, db_path):
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO monarch_synced_transactions(monarch_transaction_id) "
                "VALUES ('mon-legacy-1')"
            )
        assert config_store.monarch_intake_mode(db_path) == "profiles"

    def test_the_first_store_sync_writes_store_down(self, db_path):
        ctx = make_ctx(db_path)
        result = sync(ctx, [payload("mon-1")])
        assert result["status"] == "ok", result
        add_profile(db_path)
        assert config_store.monarch_intake_mode(db_path) == "store"

    def test_the_first_store_sync_resolves_an_account_name_saved_before_it(self, db_path):
        # No import account: the fetch itself is what names the account, and
        # the sync's own rows are classified by the resolved rule.
        rule = config_store.create_transaction_rule(
            db_path, **TestAccountConditionsResolveInStoreMode.TAG_RULE,
        )
        assert rule["conditions"][0]["value"] == "everyday card"
        result = sync(make_ctx(db_path), [payload("mon-1")])
        assert result["status"] == "ok", result
        conditions = config_store.get_transaction_rule(db_path, rule["id"])["conditions"]
        assert conditions == [{"field": "account", "op": "exact", "value": CARD_ID}]
        (row,) = stored(db_path)
        assert json.loads(row["tags_json"]) == ["card-a"]

    def test_a_profile_added_during_the_first_fetch_stops_the_store_sync(self, db_path):
        def fetch_while_a_profile_lands(*_args, **_kwargs):
            add_profile(db_path)
            return [payload("mon-1")]

        with patch(FETCH, side_effect=fetch_while_a_profile_lands):
            result = monarch_intake.sync_to_store(make_ctx(db_path))
        assert result["status"] == "skipped"
        assert result["reason"] == "intake_mode"
        assert stored(db_path) == []
        assert config_store.monarch_intake_mode(db_path) == "profiles"

    def test_a_dry_run_writes_nothing_down(self, db_path):
        sync(make_ctx(db_path), [payload("mon-1")], dry_run=True)
        add_profile(db_path)
        assert config_store.monarch_intake_mode(db_path) == "profiles"


class TestDefaultHousehold:
    def test_the_only_ledger_takes_everything(self, db_path):
        ctx = make_ctx(db_path, ledgers=ledgers(db_path, ("Main",)))
        settings = config_store.list_ledger_settings(db_path)
        assert monarch_intake._default_household(ctx, settings) == "main"

    def test_a_profile_ledger_is_not_the_household(self, db_path):
        ctx = make_ctx(db_path, ledgers=ledgers(db_path, ("Main",)))
        settings = config_store.list_ledger_settings(db_path)
        assert monarch_intake._default_household(ctx, settings, ("main",)) is None


class TestUserToday:
    def _between(self, zone, call):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        before = datetime.now(ZoneInfo(zone)).date()
        got = call()
        after = datetime.now(ZoneInfo(zone)).date()
        return got in {before, after}

    def test_is_the_date_in_the_users_zone(self):
        from istota.money._loader import user_today

        config = SimpleNamespace(
            get_user=lambda user_id: SimpleNamespace(timezone="Pacific/Kiritimati"),
        )
        assert self._between("Pacific/Kiritimati", lambda: user_today("alice", config))

    def test_falls_back_to_utc(self):
        from istota.money._loader import user_today

        assert self._between("UTC", lambda: user_today("alice", None))
        nobody = SimpleNamespace(get_user=lambda user_id: None)
        assert self._between("UTC", lambda: user_today("alice", nobody))


class TestSyncToStore:
    def test_stores_books_and_returns_the_matcher_input(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        result = sync(ctx, [
            payload("m-1"),
            payload("m-2", amount=1200.0, merchant="Example Client", statement="EXAMPLE CLIENT",
                    category="Paychecks", when=days_ago(3)),
        ])
        assert result["status"] == "ok"
        assert result["ingest"]["inserted"] == 2
        first, second = stored(db_path)
        assert (first["source"], first["source_id"], first["source_account"]) == (
            MONARCH, "m-1", CARD_ID,
        )
        entries = ledger_entries(ctx.ledgers[0]["path"])
        assert len(entries) == 2
        # One element per ledger, in the configured spelling the matcher compares.
        assert [p["ledger"] for p in result["profiles"]] == ["Household", "Studio"]
        household, studio = result["profiles"]
        assert household["status"] == studio["status"] == "ok"
        assert studio["imported"] == []
        by_id = {e.meta["id"]: e for e in entries}
        credit = next(row for row in household["imported"] if row["amount"] > 0)
        assert set(credit) == {
            "ledger", "date", "amount", "payee", "account", "income_account",
            "ledger_txn_id", "monarch_id", "currency",
        }
        assert credit["ledger"] == "Household"
        assert credit["date"] == days_ago(3)
        assert credit["amount"] == 1200.0
        assert credit["payee"] == "Example Client"
        assert credit["account"] == HOUSEHOLD_CONTRA
        assert credit["monarch_id"] == "m-2"
        assert credit["currency"] == "USD"
        entry = by_id[credit["ledger_txn_id"]]
        assert credit["income_account"] in {p.account for p in entry.postings}
        debit = next(row for row in household["imported"] if row["amount"] < 0)
        assert debit["amount"] == -4.5

    def test_pending_rows_are_skipped(self, db_path):
        map_card(db_path)
        result = sync(make_ctx(db_path), [payload("m-1"), payload("m-2", pending=True)])
        assert result["pending_skipped_count"] == 1
        assert [r["source_id"] for r in stored(db_path)] == ["m-1"]

    def test_a_second_sync_books_nothing_new_and_follows_changes(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        sync(ctx, [payload("m-1")])
        result = sync(ctx, [payload("m-1", amount=-6.0)])
        assert result["ingest"]["inserted"] == 0
        assert result["changes"]["changed"] == 1
        assert result["booking"]["replaced"] == 1
        assert all(p["imported"] == [] for p in result["profiles"])
        (row,) = stored(db_path)
        assert row["amount"] == "-6.00"
        assert len(ledger_entries(ctx.ledgers[0]["path"])) == 1

    def test_a_row_missing_from_the_window_twice_is_flagged(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        sync(ctx, [payload("m-1"), payload("m-2", amount=-7.0)])
        first = sync(ctx, [payload("m-1")])
        assert (first["changes"]["missing"], first["changes"]["absent"]) == (0, 1)
        result = sync(ctx, [payload("m-1")])
        assert result["changes"]["missing"] == 1
        missing = next(r for r in stored(db_path) if r["source_id"] == "m-2")
        assert "source_missing" in json.loads(missing["review_flags_json"])

    def test_an_unmapped_account_is_stored_and_booked_nowhere(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        result = sync(ctx, [payload("m-1", account_id=OTHER_CARD_ID)])
        assert result["ingest"]["unmapped"] == 1
        assert result["booking"]["appended"] == 0
        assert ledger_entries(ctx.ledgers[0]["path"]) == []

    def test_busy_lock_skips_without_fetching(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        with intake_ops.import_lock(db_path), patch(FETCH) as fetch:
            result = monarch_intake.sync_to_store(ctx)
        assert result == {"status": "skipped", "reason": "busy"}
        fetch.assert_not_called()
        assert stored(db_path) == []

    def test_a_refused_session_is_recorded_until_a_fetch_works(self, db_path):
        store_mode(db_path)
        ctx = make_ctx(db_path)
        with patch(FETCH, side_effect=MonarchAuthError("HTTP 401")):
            assert monarch_intake.sync_to_store(ctx)["status"] == "error"
        assert config_store.monarch_session_refused_since(db_path, "2000-01-01 00:00:00")
        # A sign-in after the refusal: the stored session has not been tried.
        assert not config_store.monarch_session_refused_since(db_path, "2999-01-01 00:00:00")

        # Any other failure says nothing about the session.
        with patch(FETCH, side_effect=RuntimeError("timeout")):
            monarch_intake.sync_to_store(ctx)
        assert config_store.monarch_session_refused_since(db_path, "2000-01-01 00:00:00")

        sync(ctx, [])
        assert not config_store.monarch_session_refused_since(db_path, "2000-01-01 00:00:00")

    def test_the_profile_sync_records_a_refused_session_too(self, db_path):
        add_profile(db_path)
        config = config_store.load_monarch(db_path)
        with patch(FETCH, side_effect=MonarchAuthError("HTTP 401")):
            result = sync_all_profiles(config, ledgers(db_path), dry_run=True, db_path=db_path)
        assert result["status"] == "error"
        assert config_store.monarch_session_refused_since(db_path, "2000-01-01 00:00:00")

    def test_a_fetch_error_is_returned_not_raised(self, db_path):
        map_card(db_path)
        with patch(FETCH, side_effect=RuntimeError("captcha required")):
            result = monarch_intake.sync_to_store(make_ctx(db_path))
        assert result["status"] == "error"
        assert "captcha required" in result["error"]
        assert stored(db_path) == []

    def test_a_refused_ledger_write_marks_that_ledger_failed(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        ctx.ledgers[0]["path"].write_text("this is not beancount {\n")
        result = sync(ctx, [payload("m-1")])
        household = result["profiles"][0]
        assert household["status"] == "error"
        assert household["error"]
        # The row is stored for a retry by the next sync.
        assert len(stored(db_path)) == 1

    def test_dry_run_writes_nothing_and_counts(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        sync(ctx, [payload("m-1")])
        before = ctx.ledgers[0]["path"].read_bytes()
        result = sync(ctx, [payload("m-1"), payload("m-2", amount=-9.0),
                            payload("m-3", account_id=OTHER_CARD_ID)], dry_run=True)
        assert result["status"] == "ok"
        assert result["dry_run"] is True
        assert result["counts"] == {"already_imported": 1, "new": 2}
        assert result["unmapped"] == 1
        assert result["profiles"] == []
        assert [r["source_id"] for r in stored(db_path)] == ["m-1"]
        assert ctx.ledgers[0]["path"].read_bytes() == before

    def test_the_classifier_is_queued_for_pending_rows(self, db_path):
        map_card(db_path)
        framework = SimpleNamespace(money=SimpleNamespace(classifier=True))
        ctx = make_ctx(db_path, framework_config=framework)
        with patch(QUEUE, return_value="request:alice:1") as queue:
            result = sync(ctx, [payload("m-1", category="Nothing Known", merchant="Mystery Shop",
                                        statement="MYSTERY SHOP")])
        assert result["classifier_queued"] is True
        batch_id = result["ingest"]["batch_id"]
        queue.assert_called_once_with(framework, "alice", batch_id)

    def test_the_classifier_is_not_queued_when_off(self, db_path):
        map_card(db_path)
        with patch(QUEUE) as queue:
            result = sync(make_ctx(db_path), [payload("m-1", category="Nothing Known")])
        assert result["classifier_queued"] is False
        queue.assert_not_called()

    def test_a_business_credit_is_matcher_input_once_per_ledger(self, db_path):
        assert "business" in {t["name"] for t in config_store.list_tags(db_path)}
        config_store.replace_ledger_routes(db_path, [
            {"ledger": "household", "takes": "all"},
            {"ledger": "studio", "takes": "tagged", "tag": "business",
             "default_contra": BUSINESS_CONTRA, "hold_model_routing": False},
        ], known_ledgers=["household", "studio"])
        config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "tag", "op": "iexact", "value": "Studio Work"}],
            actions=[{"type": "tags", "add": ["business"]}],
        )
        map_card(db_path)
        result = sync(make_ctx(db_path), [
            payload("m-1", amount=800.0, merchant="Example Client", category="Paychecks",
                    tags=["Studio Work"]),
        ])
        household, studio = result["profiles"]
        assert [r["account"] for r in household["imported"]] == [HOUSEHOLD_CONTRA]
        assert [r["account"] for r in studio["imported"]] == [BUSINESS_CONTRA]
        assert household["imported"][0]["ledger_txn_id"] != studio["imported"][0]["ledger_txn_id"]
        # The booked list names both ledgers the row landed in, with each posting account.
        (row,) = result["booked"]
        assert {b["ledger"]: b["state"] for b in row["bookings"]} == {
            "household": "booked", "studio": "booked",
        }
        assert row["tags"] == ["business"]


class TestBookedList:
    """The sync's answer lists the rows it stored or rebooked (ISSUE-1334)."""

    def test_lists_each_row_inserted_with_where_it_was_booked(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        result = sync(ctx, [
            payload("m-1", when=days_ago(5)),
            payload("m-2", amount=1200.0, merchant="Example Client", statement="EXAMPLE CLIENT",
                    category="Paychecks", when=days_ago(3)),
        ])
        assert result["status"] == "ok", result
        assert (result["booked_total"], result["booked_omitted"]) == (2, 0)
        newest, older = result["booked"]
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        assert (newest["id"], older["id"]) == (ids["m-2"], ids["m-1"])
        assert set(newest) == {
            "id", "batch_id", "date", "payee", "description", "amount", "currency",
            "account", "tags", "review_flags", "bookings",
        }
        assert newest["batch_id"] == result["ingest"]["batch_id"]
        assert newest["date"] == days_ago(3)
        assert newest["payee"] == "Example Client"
        assert newest["account"] == "Everyday Card"
        (booking,) = newest["bookings"]
        assert booking["ledger"] == "household"
        assert booking["state"] == "booked"
        postings = {
            p.account for e in ledger_entries(ctx.ledgers[0]["path"])
            if e.payee == "Example Client" for p in e.postings
        }
        assert booking["posting_account"] in postings
        assert booking["posting_account"] != HOUSEHOLD_CONTRA

    def test_a_refund_in_an_unmapped_expense_category_stays_an_expense(self, db_path):
        """ISSUE-1286: the category's group type rides the stored payload, so the
        fallback books a refund under Expenses rather than Income."""
        map_card(db_path)
        ctx = make_ctx(db_path)
        refund = payload("m-r", amount=30.0, merchant="Example Outfitters",
                         statement="EXAMPLE OUTFITTERS", category="Example Hobby")
        refund["category"]["group"] = {"id": "g-1", "type": "expense"}
        untyped = payload("m-u", amount=12.0, merchant="Example Market",
                          statement="EXAMPLE MARKET", category="Example Oddments")
        sync(ctx, [refund, untyped])
        postings = {
            e.payee: {p.account for p in e.postings}
            for e in ledger_entries(ctx.ledgers[0]["path"])
        }
        assert "Expenses:Uncategorized:ExampleHobby" in postings["Example Outfitters"]
        assert "Income:Uncategorized:ExampleOddments" in postings["Example Market"]
        stored_raw = {r["source_id"]: json.loads(r["raw_json"]) for r in stored(db_path)}
        assert stored_raw["m-r"]["category"]["group"]["type"] == "expense"

    def test_the_list_is_capped_and_says_how_many_it_left_out(self, db_path):
        map_card(db_path)
        payloads = [payload(f"m-{n}", amount=-1.0 - n, when=days_ago(n)) for n in range(1, 4)]
        with patch.object(monarch_intake, "BOOKED_LIMIT", 2):
            result = sync(make_ctx(db_path), payloads)
        assert len(result["booked"]) == 2
        assert (result["booked_total"], result["booked_omitted"]) == (3, 1)
        assert result["booked_omitted_batches"] == [result["ingest"]["batch_id"]]

    def test_rows_left_out_of_an_earlier_batch_name_that_batch(self, db_path):
        # A sync that stores nothing new has no batch of its own, so the rows
        # the cap leaves out can only be reached through the batch they are in.
        map_card(db_path)
        ctx = make_ctx(db_path)
        first = sync(ctx, [payload("m-1"), payload("m-2", amount=-7.0)])
        with patch.object(monarch_intake, "BOOKED_LIMIT", 1):
            result = sync(ctx, [payload("m-1", amount=-6.0), payload("m-2", amount=-8.0)])
        assert result["ingest"]["batch_id"] is None
        assert (result["booked_total"], result["booked_omitted"]) == (2, 1)
        assert result["booked_omitted_batches"] == [first["ingest"]["batch_id"]]

    def test_a_row_rebooked_by_a_later_sync_is_listed_and_an_unchanged_one_is_not(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        first = sync(ctx, [payload("m-1"), payload("m-2", amount=-7.0)])
        result = sync(ctx, [payload("m-1", amount=-6.0), payload("m-2", amount=-7.0)])
        assert result["ingest"]["batch_id"] is None
        (row,) = result["booked"]
        assert row["amount"] == "-6.00"
        assert row["batch_id"] == first["ingest"]["batch_id"]
        assert result["booked_total"] == 1
        quiet = sync(ctx, [payload("m-1", amount=-6.0), payload("m-2", amount=-7.0)])
        assert (quiet["booked"], quiet["booked_total"], quiet["booked_omitted"]) == ([], 0, 0)
        assert quiet["booked_omitted_batches"] == []

    def test_a_row_stored_but_booked_nowhere_is_listed_with_its_flag(self, db_path):
        map_card(db_path)
        result = sync(make_ctx(db_path), [payload("m-1", account_id=OTHER_CARD_ID)])
        (row,) = result["booked"]
        assert "unmapped_account" in row["review_flags"]
        assert row["bookings"] == []


class TestBatchRows:
    def test_pages_through_every_row_of_a_batch_in_the_booked_shape(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        result = sync(ctx, [payload(f"m-{n}", amount=-1.0 - n, when=days_ago(n))
                            for n in range(1, 4)])
        batch_id = result["ingest"]["batch_id"]
        page = intake_ops.batch_rows(ctx, batch_id, limit=2, offset=0)
        assert (page["total"], page["limit"], page["offset"]) == (3, 2, 0)
        assert page["rows"] == result["booked"][:2]
        rest = intake_ops.batch_rows(ctx, batch_id, limit=2, offset=2)
        assert rest["rows"] == result["booked"][2:]

    def test_an_unknown_batch_is_refused(self, db_path):
        from istota.money.core import intake

        with pytest.raises(intake.BatchNotFound):
            intake_ops.batch_rows(make_ctx(db_path), 999, limit=10, offset=0)


# -----------------------------------------------------------------------------
# run-scheduled and sync-monarch on intake_mode, through the real CLI
# -----------------------------------------------------------------------------

_MONARCH_TOML = (
    '[monarch]\nsession_id = "sid"\ncsrftoken = "csrf"\n\n'
    '[monarch.sync]\nlookback_days = 30\n\n'
    '[monarch.categories]\nConsulting = "Income:Consulting"\n\n'
    '[monarch.profiles.default]\nledger = "Default"\n'
)


def _cli_ctx(tmp_path, *, profiles=True):
    import tomllib

    from istota.money.cli import Context, UserContext

    ledger = tmp_path / "main.beancount"
    ledger.write_text("2024-01-01 open Assets:Bank:Checking\n"
                      "2024-01-01 open Income:Consulting\n")
    db_path = tmp_path / "data" / "money.db"
    db_path.parent.mkdir(parents=True)
    config_store.init_db(db_path)
    obj = Context()
    obj.users["default"] = UserContext(
        data_dir=tmp_path, ledgers=[{"name": "Default", "path": ledger}], db_path=db_path,
    )
    obj.activate_user("default")
    obj.secrets = {"monarch": {"session_id": "sid", "csrftoken": "csrf"}}
    cfg = config_store.monarch_config_from_toml_dict(tomllib.loads(_MONARCH_TOML))
    config_store.save_monarch(db_path, cfg, replace_collections=True)
    invoicing = config_store.invoicing_config_from_toml_dict(tomllib.loads(
        'accounting_path = "."\ninvoice_output = "invoices"\nnext_invoice_number = 1\n\n'
        '[company]\nname = "Test Co"\n'
        'payment_detection_enabled = true\npayment_detection_ledger = "Default"\n'
        'payment_detection_income_account = "Income:Consulting"\n\n'
        '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
        '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
        'income_account = "Income:Dev"\n'
    ))
    config_store.save_invoicing(db_path, invoicing, replace_collections=True)
    init_db(db_path)
    config_store.create_import_account(
        db_path, source=MONARCH, source_account=CARD_ID, label="Checking",
        ledgers={"default": "Assets:Bank:Checking"},
    )
    if not profiles:
        with get_db(db_path) as conn:
            conn.execute("DELETE FROM monarch_profiles WHERE name = 'default'")
    return obj


def _credit(amount=1200.0):
    return payload("mon-credit-1", when=date.today().isoformat(), amount=amount,
                   merchant="Acme Corp", statement="ACME CORP", category="Consulting",
                   account_name="Checking")


def _invoke(obj, args):
    from click.testing import CliRunner

    from istota.money.cli import cli

    return CliRunner().invoke(cli, ["-u", "default", *args], obj=obj)


def _invoice_status(obj, number="INV-000001"):
    out = json.loads(_invoke(obj, ["invoice", "list", "--all"]).output)
    return next(i for i in out["invoices"] if i["invoice_number"] == number)["status"]


class TestScheduledRunOnIntakeMode:
    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_store_mode_syncs_into_the_store_and_settles_the_invoice(self, mock_pdf, tmp_path):
        obj = _cli_ctx(tmp_path)
        store_mode(obj.db_path)
        created = _invoke(obj, ["invoice", "create", "acme", "-s", "dev", "-q", "8"])
        assert created.exit_code == 0, created.output
        with patch(FETCH) as fetch, \
             patch("istota.money.core.transactions.sync_all_profiles") as legacy:
            fetch.return_value = [_credit()]
            result = _invoke(obj, ["run-scheduled"])
        assert result.exit_code == 0, result.output
        legacy.assert_not_called()
        out = json.loads(result.output)
        (profile,) = out["monarch"]["profiles"]
        assert profile["ledger"] == "Default"
        assert "imported" not in profile
        (booked,) = out["monarch"]["booked"]
        assert booked["payee"] == "Acme Corp"
        assert [(b["ledger"], b["posting_account"]) for b in booked["bookings"]] == [
            ("default", "Income:Consulting"),
        ]
        assert (out["monarch"]["booked_total"], out["monarch"]["booked_omitted"]) == (1, 0)
        assert [m["invoice_number"] for m in profile["invoice_matching"]["matched"]] == [
            "INV-000001",
        ]
        assert _invoice_status(obj) == "paid"
        rows = stored(obj.db_path)
        assert [(r["source"], r["source_id"]) for r in rows] == [(MONARCH, "mon-credit-1")]
        text = (tmp_path / "main.beancount").read_text()
        assert text.count("Income:Consulting") == 2  # the open, and one posting

    def test_store_mode_runs_with_the_profiles_deleted(self, tmp_path):
        obj = _cli_ctx(tmp_path, profiles=False)
        store_mode(obj.db_path)
        with patch(FETCH) as fetch:
            fetch.return_value = [_credit()]
            result = _invoke(obj, ["run-scheduled"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["monarch"]["status"] == "ok"
        assert len(stored(obj.db_path)) == 1

    def test_store_mode_without_a_monarch_session_skips_the_sync(self, tmp_path):
        obj = _cli_ctx(tmp_path, profiles=False)
        obj.secrets = None
        with patch(FETCH) as fetch:
            result = _invoke(obj, ["run-scheduled"])
        assert result.exit_code == 0, result.output
        fetch.assert_not_called()
        assert json.loads(result.output).get("monarch") is None
        assert stored(obj.db_path) == []

    def test_store_mode_with_an_unreadable_monarch_session_still_reports(self, tmp_path):
        import sqlite3

        from istota import db

        obj = _cli_ctx(tmp_path, profiles=False)
        obj.secrets = None
        framework = tmp_path / "istota.db"
        db.init_db(framework)
        with sqlite3.connect(framework) as conn:
            conn.execute(
                "INSERT INTO secrets(user_id, service, key, encrypted_value) "
                "VALUES ('default', 'monarch', 'session_id', x'00')"
            )
        obj.framework_db_path = framework
        with patch(FETCH, side_effect=RuntimeError("no session")) as fetch:
            result = _invoke(obj, ["run-scheduled"])
        fetch.assert_called_once()
        out = json.loads(result.output)
        assert out["status"] == "error"
        assert "no session" in out["error"]

    def test_profiles_mode_still_runs_the_legacy_sync(self, tmp_path):
        obj = _cli_ctx(tmp_path)
        with patch("istota.money.monarch_intake.sync_to_store") as store, \
             patch("istota.money.core.transactions.sync_all_profiles") as legacy:
            legacy.return_value = {"status": "ok", "profiles": []}
            result = _invoke(obj, ["run-scheduled"])
        assert result.exit_code == 0, result.output
        legacy.assert_called_once()
        store.assert_not_called()

    def test_sync_monarch_uses_the_store_in_store_mode(self, tmp_path):
        obj = _cli_ctx(tmp_path)
        store_mode(obj.db_path)
        with patch(FETCH) as fetch:
            fetch.return_value = [_credit()]
            result = _invoke(obj, ["sync-monarch", "--no-match-invoices"])
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["status"] == "ok"
        assert out["ingest"]["inserted"] == 1

    def test_sync_monarch_refuses_a_ledger_in_store_mode(self, tmp_path):
        obj = _cli_ctx(tmp_path)
        store_mode(obj.db_path)
        with patch(FETCH) as fetch:
            result = _invoke(obj, ["sync-monarch", "-l", "Default"])
        out = json.loads(result.output)
        assert out["status"] == "error"
        assert "--ledger" in out["error"]
        fetch.assert_not_called()
        assert stored(obj.db_path) == []

    def test_run_scheduled_rolls_up_a_store_sync_error(self, tmp_path):
        obj = _cli_ctx(tmp_path)
        store_mode(obj.db_path)
        with patch(FETCH, side_effect=RuntimeError("rate limited")):
            result = _invoke(obj, ["run-scheduled"])
        out = json.loads(result.output)
        assert out["status"] == "error"
        assert "rate limited" in out["error"]


# -----------------------------------------------------------------------------
# The switch: preconditions, the plan, and the apply
# -----------------------------------------------------------------------------

FULLVIEW = "fidelity-fullview-csv"
STUDIO_CARD = "Studio Card (Other Bank)"
EVERYDAY_FILE_CARD = "Everyday Card (Example Bank)"
STUDIO_CONTRA = "Liabilities:Studio:Card"
INCLUDE_TAG = "Studio Work"


def studio_profile(db_path, name="studio", ledger="studio"):
    config_store.upsert_monarch_profile(
        db_path, name, ledger=ledger, default_account="Assets:Studio:Checking",
    )
    config_store.add_tag_filter(db_path, name, "include", INCLUDE_TAG)


def switch(ctx, payloads, **kwargs):
    kwargs.setdefault("cutover", date.today().isoformat())
    with patch(FETCH) as fetch:
        fetch.return_value = payloads
        return monarch_intake.switch_to_store(ctx, **kwargs)


def bookings(db_path):
    with get_db(db_path) as conn:
        return {
            (r["transaction_id"], r["ledger"]): (r["state"], r["reason"])
            for r in conn.execute("SELECT * FROM money_bookings")
        }


def routes_by_ledger(db_path):
    return {r["ledger"]: r for r in config_store.list_ledger_settings(db_path)}


class TestSwitchPreconditions:
    @pytest.fixture
    def ready(self, db_path):
        studio_profile(db_path)
        map_card(db_path)
        return make_ctx(db_path)

    def test_a_dry_run_reports_the_plan_and_writes_nothing(self, ready, db_path):
        result = switch(ready, [payload("m-1")], dry_run=True)
        assert result["ready"] is True, result["problems"]
        assert result["problems"] == []
        assert result["household"] == "household"
        planned = {r["ledger"]: r for r in result["routes"]}
        assert planned["household"]["takes"] == "all"
        assert planned["studio"]["takes"] == "tagged"
        assert planned["studio"]["tag"] == "business"
        assert planned["studio"]["books_from"] == date.today().isoformat()
        assert planned["studio"]["adopts_profile"] == "studio"
        assert planned["studio"]["default_contra"] == "Assets:Studio:Checking"
        assert [r["tag"] for r in result["include_rules"]] == [INCLUDE_TAG]
        assert result["first_sync"]["counts"] == {"new": 1}
        assert config_store.monarch_intake_mode(db_path) == "profiles"
        assert config_store.list_ledger_routes(db_path) == []

    def test_a_future_cutover_is_refused(self, ready):
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        with pytest.raises(ValueError) as exc:
            switch(ready, [payload("m-1")], cutover=tomorrow)
        assert getattr(exc.value, "field", None) == "cutover"

    def test_today_is_the_callers(self, ready, db_path):
        """A user whose day is ahead of the server's switches on their own date."""
        theirs = date.today() + timedelta(days=1)
        result = switch(ready, [payload("m-1")], cutover=theirs.isoformat(), today=theirs)
        assert result["cutover"] == theirs.isoformat()
        assert routes_by_ledger(db_path)["studio"]["books_from"] == theirs.isoformat()

    def test_pending_conversion_is_refused(self, ready, db_path):
        config_store.create_transaction_rule(
            db_path, source=MONARCH, origin="migrated",
            conditions=[{"field": "category", "op": "iexact", "value": "Studio Rent"}],
            actions=[{"type": "book", "ledger": "studio", "slot": "posting",
                      "account": "Expenses:Rent"}],
        )
        dry = switch(ready, [payload("m-1")], dry_run=True)
        assert dry["ready"] is False
        assert [p["precondition"] for p in dry["problems"]] == ["conversion"]
        with pytest.raises(config_store.SwitchRefused) as exc:
            switch(ready, [payload("m-1")])
        assert [p["precondition"] for p in exc.value.problems] == ["conversion"]
        assert config_store.monarch_intake_mode(db_path) == "profiles"

    def test_no_household_ledger_is_refused(self, db_path):
        studio_profile(db_path)
        map_card(db_path)
        # The first ledger takes everything when nothing routes, and here it
        # is the profile's, which cannot be the household.
        config_store.set_ledger_order(db_path, ["studio", "main"],
                                      known_ledgers=["main", "studio"])
        ctx = make_ctx(db_path, ledgers=ledgers(db_path, ("Main", "Studio")))
        dry = switch(ctx, [payload("m-1")], dry_run=True)
        assert "household" in [p["precondition"] for p in dry["problems"]]
        chosen = switch(ctx, [payload("m-1")], dry_run=True, household="main")
        assert chosen["household"] == "main"
        assert "household" not in [p["precondition"] for p in chosen["problems"]]

    def test_an_archived_household_is_refused(self, ready, db_path):
        config_store.set_ledger_order(db_path, ["studio", "household"],
                                      known_ledgers=["household", "studio"])
        with get_db(db_path) as conn:
            conn.execute(
                "UPDATE ledger_routes SET archived_at = '2026-01-01' WHERE ledger = 'household'"
            )
        dry = switch(ready, [payload("m-1")], dry_run=True)
        assert "household" in [p["precondition"] for p in dry["problems"]]

    def test_an_unmapped_monarch_account_is_refused_with_a_proposal(self, ready, db_path):
        config_store.set_account_map_entry(db_path, "studio", "Studio Card", STUDIO_CONTRA)
        dry = switch(ready, [
            payload("m-1"),
            payload("m-2", account_id=OTHER_CARD_ID, account_name="Studio Card"),
        ], dry_run=True)
        assert [p["precondition"] for p in dry["problems"]] == ["accounts"]
        assert dry["problems"][0]["accounts"] == ["Studio Card"]
        proposal = {a["label"]: a for a in dry["accounts"]}
        studio_card = proposal["Studio Card"]
        assert studio_card["source_account"] == OTHER_CARD_ID
        assert studio_card["import_account_id"] is None
        assert studio_card["ready"] is False
        assert studio_card["ledgers"]["studio"] == STUDIO_CONTRA
        assert studio_card["ledgers"]["household"] == "Liabilities:StudioCard"
        assert set(studio_card["suggested"]) == {"household", "studio"}
        assert proposal["Everyday Card"]["ready"] is True
        assert proposal["Everyday Card"]["import_account_id"] is not None

    def test_a_card_is_suggested_as_a_liability_in_household(self, ready, db_path):
        """The root follows what the account map books the account to, then the
        card words in its name, so "Example (Travel Visa)" is not an asset."""
        config_store.set_account_map_entry(
            db_path, "studio", "Example (Travel Visa)", "Liabilities:Visa-Travel",
        )
        dry = switch(ready, [
            payload("m-1"),
            payload("m-2", account_id=OTHER_CARD_ID, account_name="Example (Travel Visa)"),
            payload("m-3", account_id="acct-amex", account_name="Amex (Example)"),
            payload("m-4", account_id="acct-savings", account_name="Example Savings"),
        ], dry_run=True)
        household = {a["label"]: a["ledgers"]["household"] for a in dry["accounts"]
                     if not a["import_account_id"]}
        assert household["Example (Travel Visa)"].startswith("Liabilities:")
        assert household["Amex (Example)"].startswith("Liabilities:")
        assert household["Example Savings"].startswith("Assets:")

    def test_an_import_account_without_a_household_account_is_refused(self, db_path):
        studio_profile(db_path)
        config_store.create_import_account(
            db_path, source=MONARCH, source_account=CARD_ID, label="Everyday Card",
            ledgers={"studio": STUDIO_CONTRA},
        )
        dry = switch(make_ctx(db_path), [payload("m-1")], dry_run=True)
        assert [p["precondition"] for p in dry["problems"]] == ["accounts"]

    def test_an_account_map_name_not_seen_is_a_notice(self, ready, db_path):
        config_store.set_account_map_entry(db_path, "studio", "Old Card", STUDIO_CONTRA)
        dry = switch(ready, [payload("m-1")], dry_run=True)
        assert dry["ready"] is True
        old = next(a for a in dry["accounts"] if a["label"] == "Old Card")
        assert (old["seen"], old["source_account"]) == (False, None)
        assert any(n["kind"] == "account_not_seen" for n in dry["notices"])

    def test_ledgerless_rules_with_several_profiles_are_refused(self, ready, db_path):
        studio_profile(db_path, name="side", ledger="household")
        config_store.create_transaction_rule(
            db_path, source="", conditions=[{"field": "tag", "op": "iexact", "value": "Hidden"}],
            actions=[{"type": "skip"}],
        )
        dry = switch(ready, [payload("m-1")], dry_run=True)
        assert "ledgerless_rules" in [p["precondition"] for p in dry["problems"]]

    def test_a_second_switch_is_refused(self, ready, db_path):
        switch(ready, [payload("m-1")])
        with pytest.raises(config_store.SwitchRefused) as exc:
            switch(ready, [payload("m-1")])
        assert [p["precondition"] for p in exc.value.problems] == ["intake_mode"]

    def test_a_failed_fetch_is_raised_as_such(self, ready):
        with patch(FETCH, side_effect=RuntimeError("captcha required")):
            with pytest.raises(monarch_intake.MonarchFetchFailed) as exc:
                monarch_intake.switch_to_store(ready, cutover=date.today().isoformat())
        assert "captcha required" in str(exc.value)


class TestSwitchApply:
    @pytest.fixture
    def ready(self, db_path):
        studio_profile(db_path)
        map_card(db_path)
        return make_ctx(db_path)

    def test_writes_the_routes_the_include_rule_and_the_mode(self, ready, db_path):
        cutover = days_ago(2)
        result = switch(ready, [payload("m-1")], cutover=cutover)
        assert result["status"] == "ok"
        routes = routes_by_ledger(db_path)
        assert routes["household"]["takes"] == "all"
        studio = routes["studio"]
        assert (studio["takes"], studio["tag"], studio["books_from"], studio["adopts_profile"]) == (
            "tagged", "business", cutover, "studio",
        )
        assert config_store.monarch_intake_mode(db_path) == "store"
        (rule,) = [r for r in config_store.list_transaction_rules(db_path, source=MONARCH)
                   if r["conditions"] == [{"field": "tag", "op": "iexact",
                                           "value": INCLUDE_TAG}]]
        assert rule["origin"] == "migrated"
        assert rule["actions"] == [{"type": "tags", "add": ["business"]}]

    def test_the_next_sync_books_business_rows_into_both_and_adopts_legacy(self, ready, db_path):
        switch(ready, [payload("m-1")], cutover=days_ago(10))
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO monarch_synced_transactions(monarch_transaction_id, profile,"
                " posted_account, contra_account, amount, txn_date)"
                " VALUES ('m-legacy', 'studio', 'Expenses:Software', 'Assets:Studio:Checking',"
                " -21.0, ?)", (days_ago(4),),
            )
        sync(ready, [
            payload("m-1"),
            payload("m-biz", amount=-30.0, merchant="Sample Software Co", tags=[INCLUDE_TAG],
                    when=days_ago(3)),
            payload("m-legacy", amount=-21.0, merchant="Sample Software Co",
                    tags=[INCLUDE_TAG], when=days_ago(4)),
        ])
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        states = bookings(db_path)
        assert states[(ids["m-1"], "household")][0] == "booked"
        assert (ids["m-1"], "studio") not in states
        assert states[(ids["m-biz"], "studio")][0] == "booked"
        assert states[(ids["m-biz"], "household")][0] == "booked"
        assert states[(ids["m-legacy"], "studio")][0] == "legacy"
        assert states[(ids["m-legacy"], "household")][0] == "booked"
        studio_entries = ledger_entries(ready.ledgers[1]["path"])
        assert len(studio_entries) == 1

    def test_one_profile_rescopes_the_ledgerless_rules(self, ready, db_path):
        skip = config_store.create_transaction_rule(
            db_path, source="", conditions=[{"field": "tag", "op": "iexact", "value": "Hidden"}],
            actions=[{"type": "skip"}],
        )
        book = config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "account", "op": "exact", "value": CARD_ID}],
            actions=[{"type": "book", "slot": "contra", "account": STUDIO_CONTRA}],
        )
        dry = switch(ready, [payload("m-1")], dry_run=True)
        assert {r["id"] for r in dry["rescope"]} == {skip["id"], book["id"]}
        switch(ready, [payload("m-1")])
        assert config_store.get_transaction_rule(db_path, skip["id"])["actions"] == [
            {"type": "skip", "ledger": "studio"},
        ]
        assert config_store.get_transaction_rule(db_path, book["id"])["actions"] == [
            {"type": "book", "ledger": "studio", "slot": "contra", "account": STUDIO_CONTRA},
        ]

    def test_a_rule_edited_after_the_plan_refuses_the_apply(self, ready, db_path):
        rule = config_store.create_transaction_rule(
            db_path, source="", conditions=[{"field": "tag", "op": "iexact", "value": "Hidden"}],
            actions=[{"type": "skip"}],
        )
        real_list = config_store.ledgerless_rules

        def stale(path):
            rows = real_list(path)
            config_store.update_transaction_rule(
                db_path, rule["id"], source="", priority=60,
                conditions=rule["conditions"], actions=rule["actions"],
            )
            return rows

        with patch.object(config_store, "ledgerless_rules", side_effect=stale):
            with pytest.raises(config_store.SwitchRefused) as exc:
                switch(ready, [payload("m-1")])
        assert [p["precondition"] for p in exc.value.problems] == ["ledgerless_rules"]
        assert config_store.monarch_intake_mode(db_path) == "profiles"
        assert config_store.list_ledger_routes(db_path) == []

    def test_the_apply_is_refused_while_an_import_runs(self, ready, db_path):
        with intake_ops.import_lock(db_path):
            with pytest.raises(intake_ops.ImportBusy):
                switch(ready, [payload("m-1")])
        assert config_store.monarch_intake_mode(db_path) == "profiles"


CONSULTING_TAG = "Consulting Work"


def consulting_profile(db_path):
    config_store.upsert_monarch_profile(
        db_path, "consulting", ledger="consulting",
        default_account="Assets:Consulting:Checking",
    )
    config_store.add_tag_filter(db_path, "consulting", "include", CONSULTING_TAG)


def include_rules(db_path):
    return {
        rule["conditions"][0]["value"]: rule["actions"]
        for rule in config_store.list_transaction_rules(db_path, source=MONARCH)
        if rule["origin"] == "migrated" and rule["conditions"][0]["field"] == "tag"
    }


def set_routes(db_path, routes, known=("household", "studio", "consulting")):
    tags = sorted({r["tag"] for r in routes if r.get("tag")})
    if tags:
        config_store.ensure_tags(db_path, tags)
    config_store.replace_ledger_routes(db_path, routes, known_ledgers=list(known))


class TestSwitchRouteTags:
    """ISSUE-1307: each adopted ledger takes a tag of its own, a tagged route
    already there keeps its tag, contra and hold, and the dry run says which
    routes the switch changes."""

    @pytest.fixture
    def three(self, db_path):
        studio_profile(db_path)
        consulting_profile(db_path)
        map_card(db_path)
        return make_ctx(db_path, ledgers=ledgers(db_path, ("Household", "Studio", "Consulting")))

    def test_two_profiles_book_into_their_own_ledgers_only(self, three, db_path):
        result = switch(three, [payload("m-1")], cutover=days_ago(10))
        assert result["status"] == "ok"
        routes = routes_by_ledger(db_path)
        tags = {ledger: routes[ledger]["tag"] for ledger in ("studio", "consulting")}
        assert {routes[ledger]["takes"] for ledger in tags} == {"tagged"}
        # The first profile ledger takes the business tag, the other its own name.
        assert sorted(tags.values()) == ["business", "studio"]
        rules = include_rules(db_path)
        assert rules[INCLUDE_TAG] == [{"type": "tags", "add": [tags["studio"]]}]
        assert rules[CONSULTING_TAG] == [{"type": "tags", "add": [tags["consulting"]]}]

        sync(three, [
            payload("m-studio", amount=-30.0, merchant="Sample Software Co",
                    tags=[INCLUDE_TAG], when=days_ago(3)),
            payload("m-consult", amount=-12.0, merchant="Sample Print Shop",
                    tags=[CONSULTING_TAG], when=days_ago(3)),
        ])
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        states = bookings(db_path)
        assert {ledger for (tid, ledger) in states if tid == ids["m-studio"]} == {
            "household", "studio",
        }
        assert {ledger for (tid, ledger) in states if tid == ids["m-consult"]} == {
            "household", "consulting",
        }

    def test_a_tagged_route_keeps_its_tag_contra_and_hold(self, db_path):
        studio_profile(db_path)
        map_card(db_path)
        set_routes(db_path, [
            {"ledger": "studio", "takes": "tagged", "tag": "studio",
             "default_contra": "Assets:X", "hold_model_routing": False},
        ], known=("household", "studio"))
        ctx = make_ctx(db_path)
        dry = switch(ctx, [payload("m-1")], dry_run=True)
        assert dry["ready"] is True, dry["problems"]
        planned = {r["ledger"]: r for r in dry["routes"]}
        assert (planned["studio"]["tag"], planned["studio"]["default_contra"],
                planned["studio"]["hold_model_routing"]) == ("studio", "Assets:X", False)
        assert planned["studio"]["changes"] == []
        assert dry["include_rules"] == [{"tag": INCLUDE_TAG, "adds": ["studio"]}]
        assert "route_changed" not in [n["kind"] for n in dry["notices"]]

        switch(ctx, [payload("m-1")])
        studio = routes_by_ledger(db_path)["studio"]
        assert (studio["takes"], studio["tag"], studio["default_contra"],
                studio["hold_model_routing"]) == ("tagged", "studio", "Assets:X", False)
        assert include_rules(db_path)[INCLUDE_TAG] == [{"type": "tags", "add": ["studio"]}]

    def test_the_dry_run_names_a_route_it_changes(self, db_path):
        studio_profile(db_path)
        map_card(db_path)
        set_routes(db_path, [
            {"ledger": "studio", "takes": "all", "default_contra": "Assets:X"},
        ], known=("household", "studio"))
        dry = switch(make_ctx(db_path), [payload("m-1")], dry_run=True)
        planned = {r["ledger"]: r for r in dry["routes"]}
        assert {c["field"] for c in planned["studio"]["changes"]} == {
            "takes", "tag", "default_contra",
        }
        (notice,) = [n for n in dry["notices"] if n["kind"] == "route_changed"]
        assert notice["ledger"] == "studio"
        assert "#business" in notice["message"]

    def test_the_no_include_tag_notice_names_the_routes_tag(self, db_path):
        config_store.upsert_monarch_profile(
            db_path, "studio", ledger="studio", default_account="Assets:Studio:Checking",
        )
        map_card(db_path)
        set_routes(db_path, [
            {"ledger": "studio", "takes": "tagged", "tag": "studio",
             "default_contra": "Assets:X"},
        ], known=("household", "studio"))
        dry = switch(make_ctx(db_path), [payload("m-1")], dry_run=True)
        (notice,) = [n for n in dry["notices"] if n["kind"] == "no_include_tag"]
        assert "#studio" in notice["message"]

    @staticmethod
    def _tags(stored, adopts, household="household"):
        routes = config_store.monarch_switch_routes(
            stored, household=household, adopts=adopts,
            default_contras={ledger: "Assets:X" for ledger in adopts}, cutover=days_ago(1),
        )
        return {r["ledger"]: r["tag"] for r in routes if r["takes"] == "tagged"}

    def test_a_ledger_named_business_keeps_the_business_tag(self):
        tags = self._tags([], {"studio": "Studio", "business": "Business"})
        assert tags == {"studio": "studio", "business": "business"}

    def test_a_default_tag_another_route_takes_gets_a_number(self):
        stored = [{"ledger": "other", "takes": "tagged", "tag": "consulting",
                   "default_contra": "Assets:O", "hold_model_routing": True,
                   "books_from": None, "adopts_profile": "", "archived_at": None}]
        tags = self._tags(stored, {"studio": "Studio", "consulting": "Consulting"})
        assert tags == {"other": "consulting", "studio": "business",
                        "consulting": "consulting-2"}
        assert config_store.switch_tag_collisions(
            [{"ledger": k, "takes": "tagged", "tag": v} for k, v in tags.items()],
            {"studio": "Studio", "consulting": "Consulting"},
        ) == []

    def test_a_ledger_name_that_is_no_tag_is_made_one(self, db_path):
        """A ledger found by its file's stem may hold a space."""
        studio_profile(db_path)
        studio_profile(db_path, name="workshop", ledger="studio llc")
        map_card(db_path)
        ctx = make_ctx(db_path, ledgers=ledgers(db_path, ("Household", "Studio", "Studio LLC")))
        dry = switch(ctx, [payload("m-1")], dry_run=True)
        assert dry["ready"] is True, dry["problems"]
        planned = {r["ledger"]: r["tag"] for r in dry["routes"] if r["takes"] == "tagged"}
        assert sorted(planned.values()) == ["business", "studio-llc"]
        assert switch(ctx, [payload("m-1")])["status"] == "ok"
        assert routes_by_ledger(db_path)["studio llc"]["tag"] == planned["studio llc"]

    def test_an_archived_route_on_the_same_tag_is_no_collision(self):
        routes = [{"ledger": "old", "takes": "tagged", "tag": "studio"},
                  {"ledger": "studio", "takes": "tagged", "tag": "studio"}]
        adopts = {"studio": "Studio"}
        assert config_store.switch_tag_collisions(routes, adopts) != []
        assert config_store.switch_tag_collisions(routes, adopts, {"old"}) == []

    def test_a_profile_on_the_household_ledger_writes_no_include_rule(self, db_path):
        studio_profile(db_path, name="home", ledger="household")
        map_card(db_path)
        dry = switch(make_ctx(db_path), [payload("m-1")], dry_run=True)
        assert dry["include_rules"] == []

    def test_two_adopted_ledgers_on_one_tag_are_refused(self, three, db_path):
        set_routes(db_path, [
            {"ledger": "studio", "takes": "tagged", "tag": "work",
             "default_contra": "Assets:X"},
            {"ledger": "consulting", "takes": "tagged", "tag": "work",
             "default_contra": "Assets:Y"},
        ])
        dry = switch(three, [payload("m-1")], dry_run=True)
        (problem,) = [p for p in dry["problems"] if p["precondition"] == "profiles"]
        assert "studio" in problem["message"] and "consulting" in problem["message"]
        assert "#work" in problem["message"]
        with pytest.raises(config_store.SwitchRefused):
            switch(three, [payload("m-1")])
        assert config_store.monarch_intake_mode(db_path) == "profiles"


# -----------------------------------------------------------------------------
# ISSUE-1288: store rows carry Monarch's account id, not its display name
# -----------------------------------------------------------------------------


def account_rules(db_path):
    return [r for r in config_store.list_transaction_rules(db_path, source=MONARCH)
            if any(c["field"] == "account" for c in r["conditions"])]


def retired_backup(db_path):
    with get_db(db_path) as conn:
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'monarch_account_rules_retired'"
        ).fetchone()
    return json.loads(row["value"]) if row else []


class TestAccountMapRulesRetireInStoreMode:
    @pytest.fixture
    def ready(self, db_path):
        studio_profile(db_path)
        map_card(db_path)
        return make_ctx(db_path)

    def test_the_switch_retires_display_name_map_rules_and_keeps_id_rules(self, ready, db_path):
        config_store.set_account_map_entry(db_path, "studio", "Everyday Card", STUDIO_CONTRA)
        kept = config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "account", "op": "exact", "value": CARD_ID}],
            actions=[{"type": "book", "ledger": "studio", "slot": "contra",
                      "account": STUDIO_CONTRA}],
        )
        (named,) = [r for r in account_rules(db_path) if r["id"] != kept["id"]]
        dry = switch(ready, [payload("m-1")], dry_run=True)
        assert [r["id"] for r in dry["retire"]] == [named["id"]]
        result = switch(ready, [payload("m-1")])
        assert result["status"] == "ok"
        assert result["retired"] == [named["id"]]
        assert [r["id"] for r in account_rules(db_path)] == [kept["id"]]
        assert config_store.get_account_map(db_path, "studio") == {CARD_ID: STUDIO_CONTRA}
        assert [r["id"] for r in retired_backup(db_path)] == [named["id"]]

    def test_a_switched_database_retires_them_once_at_init(self, db_path):
        studio_profile(db_path)
        map_card(db_path)
        config_store.set_account_map_entry(db_path, "studio", "Everyday Card", STUDIO_CONTRA)
        store_mode(db_path)
        config_store._INITIALISED.clear()
        config_store.init_db(db_path)
        assert account_rules(db_path) == []
        assert len(retired_backup(db_path)) == 1

        # Once only: the known ids can change later, and a rule that was live
        # when the retirement ran must not be taken by a second pass.
        late = config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "account", "op": "exact", "value": OTHER_CARD_ID}],
            actions=[{"type": "book", "ledger": "studio", "slot": "contra",
                      "account": STUDIO_CONTRA}],
        )
        config_store._INITIALISED.clear()
        config_store.init_db(db_path)
        assert [r["id"] for r in account_rules(db_path)] == [late["id"]]

    def test_the_switch_resolves_other_rules_and_leaves_a_contra_rule(self, ready, db_path):
        tag = config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "account", "op": "iexact", "value": "Everyday Card"}],
            actions=[{"type": "tags", "add": ["card-a"]}],
        )
        contra = config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "account", "op": "iexact", "value": "Everyday Card"},
                        {"field": "payee", "op": "contains", "value": "Coffee"}],
            actions=[{"type": "book", "ledger": "studio", "slot": "contra",
                      "account": STUDIO_CONTRA}],
        )
        dry = switch(ready, [payload("m-1")], dry_run=True)
        assert [r["id"] for r in dry["resolve"]] == [tag["id"]]
        result = switch(ready, [payload("m-1")])
        assert result["resolved"] == [tag["id"]]
        assert config_store.get_transaction_rule(db_path, tag["id"])["conditions"] == [
            {"field": "account", "op": "exact", "value": CARD_ID},
        ]
        assert config_store.get_transaction_rule(db_path, contra["id"])["conditions"] == (
            contra["conditions"]
        )
        sync(ready, [payload("m-2")])
        (row,) = [r for r in stored(db_path) if r["source_id"] == "m-2"]
        assert "card-a" in json.loads(row["tags_json"])

    def test_profiles_mode_keeps_them(self, ready, db_path):
        config_store.set_account_map_entry(db_path, "studio", "Everyday Card", STUDIO_CONTRA)
        config_store._INITIALISED.clear()
        config_store.init_db(db_path)
        assert config_store.get_account_map(db_path, "studio") == {
            "Everyday Card": STUDIO_CONTRA,
        }


class TestAccountMapWritesInStoreMode:
    @pytest.fixture
    def switched(self, db_path):
        studio_profile(db_path)
        map_card(db_path)
        store_mode(db_path)
        return db_path

    def test_a_display_name_key_is_refused(self, switched):
        with pytest.raises(config_store.AccountMapRetiredError):
            config_store.set_account_map_entry(
                switched, "studio", "Everyday Card", STUDIO_CONTRA,
            )
        with pytest.raises(config_store.AccountMapRetiredError):
            config_store.replace_account_map(
                switched, "studio", {"Everyday Card": STUDIO_CONTRA},
            )
        assert account_rules(switched) == []

    def test_an_account_id_key_is_written(self, switched):
        assert config_store.set_account_map_entry(
            switched, "studio", CARD_ID, STUDIO_CONTRA,
        ) == "created"

    def test_a_config_import_keeps_id_keys_and_refuses_names(self, switched):
        config_store.set_account_map_entry(switched, "studio", CARD_ID, STUDIO_CONTRA)
        cfg = config_store.load_monarch(switched)
        config_store.save_monarch(switched, cfg, replace_collections=False)
        assert config_store.get_account_map(switched, "studio") == {CARD_ID: STUDIO_CONTRA}
        cfg.accounts = {"Everyday Card": HOUSEHOLD_CONTRA}
        with pytest.raises(config_store.AccountMapRetiredError):
            config_store.save_monarch(switched, cfg, replace_collections=False)

    def test_an_any_source_account_rule_reads_back_and_saves(self, switched):
        config_store.create_transaction_rule(
            switched, source="",
            conditions=[{"field": "account", "op": "iexact", "value": "Brokerage X1"}],
            actions=[{"type": "book", "slot": "contra", "account": "Assets:Brokerage"}],
        )
        config_store.save_monarch(
            switched, config_store.load_monarch(switched), replace_collections=False,
        )
        config_store.replace_account_map(
            switched, None, config_store.get_account_map(switched, None),
        )
        assert config_store.get_account_map(switched, None) == {
            "Brokerage X1": "Assets:Brokerage",
        }

    def test_the_switch_does_not_ask_to_scope_a_rule_it_retires(self, db_path):
        studio_profile(db_path)
        studio_profile(db_path, name="workshop", ledger="workshop")
        map_card(db_path)
        config_store.set_account_map_entry(db_path, None, "Everyday Card", STUDIO_CONTRA)
        assert config_store.ledgerless_rules(db_path) == []

    def test_profiles_mode_still_takes_display_names(self, db_path):
        studio_profile(db_path)
        assert config_store.set_account_map_entry(
            db_path, "studio", "Everyday Card", STUDIO_CONTRA,
        ) == "created"


class TestAccountConditionsResolveInStoreMode:
    TAG_RULE = {
        "source": MONARCH,
        "conditions": [{"field": "account", "op": "iexact", "value": "everyday card"}],
        "actions": [{"type": "tags", "add": ["card-a"]}],
    }

    def test_a_saved_display_name_becomes_the_account_id(self, db_path):
        map_card(db_path)
        store_mode(db_path)
        rule = config_store.create_transaction_rule(db_path, **self.TAG_RULE)
        assert rule["conditions"] == [{"field": "account", "op": "exact", "value": CARD_ID}]
        updated = config_store.update_transaction_rule(db_path, rule["id"], **self.TAG_RULE)
        assert updated["conditions"] == rule["conditions"]

    def test_profiles_mode_saves_the_display_name(self, db_path):
        map_card(db_path)
        rule = config_store.create_transaction_rule(db_path, **self.TAG_RULE)
        assert rule["conditions"] == self.TAG_RULE["conditions"]

    def test_a_name_two_accounts_share_is_refused(self, db_path):
        map_card(db_path)
        config_store.create_import_account(
            db_path, source=MONARCH, source_account=OTHER_CARD_ID, label="Everyday Card",
            ledgers={"household": HOUSEHOLD_CONTRA},
        )
        store_mode(db_path)
        with pytest.raises(ValueError, match=OTHER_CARD_ID):
            config_store.create_transaction_rule(db_path, **self.TAG_RULE)

    def test_a_name_no_account_has_had_is_refused_and_an_unseen_id_kept(self, db_path):
        map_card(db_path)
        store_mode(db_path)
        with pytest.raises(ValueError) as exc:
            config_store.create_transaction_rule(db_path, **{
                **self.TAG_RULE,
                "conditions": [{"field": "account", "op": "exact", "value": "Evryday Card"}],
            })
        assert exc.value.field == "conditions[0].value"
        rule = config_store.create_transaction_rule(db_path, **{
            **self.TAG_RULE,
            "conditions": [{"field": "account", "op": "exact", "value": OTHER_CARD_ID}],
        })
        assert rule["conditions"][0]["value"] == OTHER_CARD_ID

    def test_the_current_name_from_a_stored_row_resolves(self, db_path):
        map_card(db_path)
        store_mode(db_path)
        sync(make_ctx(db_path), [payload("m-1", account_name="Renamed Card")])
        rule = config_store.create_transaction_rule(db_path, **{
            **self.TAG_RULE,
            "conditions": [{"field": "account", "op": "exact", "value": "Renamed Card"}],
        })
        assert rule["conditions"][0]["value"] == CARD_ID

    def test_the_rule_test_matches_what_the_run_will(self, db_path):
        from istota.money.core import rules as rule_engine
        from istota.money.core.transactions import run_rule_test

        map_card(db_path)
        store_mode(db_path)
        config_store.create_transaction_rule(db_path, **self.TAG_RULE)
        txn = rule_engine.rule_test_transaction({"account": "Everyday Card", "amount": "-4.50"})
        report = run_rule_test(db_path, txn, ledger="household", source=MONARCH)
        assert report["classification"]["tags"] == ["card-a"]
        assert report["account"] == {"given": "Everyday Card", "matched_as": CARD_ID}

    def test_a_display_name_rule_tags_the_next_sync(self, db_path):
        map_card(db_path)
        store_mode(db_path)
        config_store.create_transaction_rule(db_path, **self.TAG_RULE)
        sync(make_ctx(db_path), [payload("m-1")])
        (row,) = stored(db_path)
        assert "card-a" in json.loads(row["tags_json"])


def _fullview_date(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%b-%d-%Y")


def file_rows_before_switch(db_path):
    """Four file rows booked before the switch, all into studio by the
    first-ledger fallback: studio comes first and no route is set."""
    from .fullview_export import Row, write_fullview_csv

    studio_profile(db_path)
    map_card(db_path)
    # Studio first: with no routes it takes every file row.
    ctx = make_ctx(db_path, ledgers=ledgers(db_path, ("Studio", "Household")))
    config_store.set_ledger_order(db_path, ["studio", "household"],
                                  known_ledgers=["studio", "household"])
    config_store.create_import_account(
        db_path, source=FULLVIEW, source_account=EVERYDAY_FILE_CARD, label="Everyday",
        ledgers={"studio": "Liabilities:Studio:Everyday", "household": HOUSEHOLD_CONTRA},
    )
    config_store.create_import_account(
        db_path, source=FULLVIEW, source_account=STUDIO_CARD, label="Studio card",
        ledgers={"studio": STUDIO_CONTRA, "household": "Liabilities:Example:Studio"},
        tags=["business"],
    )
    export = write_fullview_csv(db_path.parent / "Transactions.csv", [
        Row("Corner Bakery Example", _fullview_date(days_ago(5)), "Food", "Groceries",
            "EXPENSE", EVERYDAY_FILE_CARD, "-12.34"),
        Row("Sample Software Co", _fullview_date(days_ago(5)), "Business & services",
            "Software", "EXPENSE", STUDIO_CARD, "-21.00"),
        Row("Example Hosting", _fullview_date(days_ago(90)), "Business & services",
            "Software", "EXPENSE", STUDIO_CARD, "-9.00"),
        Row("Example Domains", _fullview_date(date.today().isoformat()),
            "Business & services", "Software", "EXPENSE", STUDIO_CARD, "-15.00"),
    ])
    staged = intake_ops.stage(ctx, export)
    intake_ops.commit(ctx, staged["batch_id"], framework_config=None, user_id="alice")
    return ctx


class TestSwitchSyncsStoredRowsAgain:
    """File rows booked before the switch, by the first-ledger fallback, are
    booked again under the new routes: an entry studio's route no longer
    takes comes out, and one it takes but would not book now stays, flagged."""

    @pytest.fixture
    def ctx(self, db_path):
        return file_rows_before_switch(db_path)

    def _ids(self, db_path):
        return {r["src_payee"]: r["id"] for r in stored(db_path)}

    def test_every_row_is_booked_in_studio_before_the_switch(self, ctx, db_path):
        assert {state for (_, ledger), (state, _) in bookings(db_path).items()
                if ledger == "studio"} == {"booked"}
        assert len(ledger_entries(ctx.ledgers[0]["path"])) == 4
        assert ledger_entries(ctx.ledgers[1]["path"]) == []

    def test_the_dry_run_counts_the_rows_and_what_would_move(self, ctx, db_path):
        result = switch(ctx, [payload("m-1")], dry_run=True)
        resync = result["resync"]
        assert resync["rows"] == 4
        assert resync["current"] == {"studio": {"booked": 4}}
        # Only the row studio's route no longer takes comes out; the two
        # business rows before the cutover stay booked and are flagged.
        assert resync["would"]["studio"] == {"remove": 1, "flagged": 2}
        assert resync["would"]["household"] == {"append": 4}
        assert len(ledger_entries(ctx.ledgers[0]["path"])) == 4

    def test_the_apply_takes_out_only_what_studio_no_longer_takes(self, ctx, db_path):
        result = switch(ctx, [payload("m-1")])
        ids = self._ids(db_path)
        states = bookings(db_path)
        # Not business: out of studio, into household.
        assert states[(ids["Corner Bakery Example"], "studio")] == ("removed", "")
        # Business, before the cutover: the entry stays, with the reason a
        # row imported now would be held for, so Review can show it.
        assert states[(ids["Sample Software Co"], "studio")] == ("booked", "before_books_from")
        assert states[(ids["Example Hosting"], "studio")] == ("booked", "before_books_from")
        # Business, on the cutover: stays where it is, unflagged.
        assert states[(ids["Example Domains"], "studio")] == ("booked", "")
        for row_id in ids.values():
            assert states[(row_id, "household")][0] == "booked"
        studio_entries = ledger_entries(ctx.ledgers[0]["path"])
        assert sorted(e.payee for e in studio_entries) == [
            "Example Domains", "Example Hosting", "Sample Software Co",
        ]
        assert len(ledger_entries(ctx.ledgers[1]["path"])) == 4
        rows = {r["id"]: r for r in stored(db_path)}
        for name in ("Sample Software Co", "Example Hosting"):
            assert "held" in json.loads(rows[ids[name]]["review_flags_json"])
        assert "held" not in json.loads(rows[ids["Example Domains"]]["review_flags_json"])
        assert result["resync"]["removed"] == 1
        assert result["resync"]["flagged"] == 2

    def test_a_later_sync_leaves_the_switched_rows_as_they_are(self, ctx, db_path):
        from istota.money.core import intake

        switch(ctx, [payload("m-1")])
        before = bookings(db_path)
        config = intake_ops.load_config(ctx, rules=False)
        with get_db(db_path) as conn:
            result = intake.sync_rows(conn, list(self._ids(db_path).values()), **config)
        assert bookings(db_path) == before
        assert (result.appended, result.removed, result.flagged) == (0, 0, 0)

    def test_leave_out_and_book_into_settle_a_flagged_entry(self, ctx, db_path):
        from istota.money.core import intake

        switch(ctx, [payload("m-1")])
        ids = self._ids(db_path)
        config = intake_ops.load_config(ctx, rules=False)
        with get_db(db_path) as conn:
            intake.leave_out(conn, [ids["Example Hosting"]], "studio", **config)
            intake.book_into(conn, [ids["Sample Software Co"]], "studio", **config)
        states = bookings(db_path)
        assert states[(ids["Example Hosting"], "studio")] == ("removed", "")
        assert states[(ids["Sample Software Co"], "studio")] == ("booked", "")
        rows = {r["id"]: r for r in stored(db_path)}
        assert "held" not in json.loads(rows[ids["Sample Software Co"]]["review_flags_json"])
        assert sorted(e.payee for e in ledger_entries(ctx.ledgers[0]["path"])) == [
            "Example Domains", "Sample Software Co",
        ]


class TestSwitchResumes:
    """The config half of the switch commits first; booking the stored rows
    again under the new routes is finished by the next sync if it fails."""

    @pytest.fixture
    def ctx(self, db_path):
        return file_rows_before_switch(db_path)

    def _corner_bakery(self, db_path):
        return next(r["id"] for r in stored(db_path) if r["src_payee"] == "Corner Bakery Example")

    def test_a_resync_that_raises_is_partial_and_the_next_sync_finishes_it(self, ctx, db_path):
        from istota.money.core import intake

        with patch.object(intake, "sync_rows", side_effect=RuntimeError("disk full")):
            result = switch(ctx, [payload("m-1")])
        assert result["status"] == "partial"
        assert "disk full" in result["error"]
        assert result["resync"] is None
        assert config_store.monarch_intake_mode(db_path) == "store"
        assert config_store.get_meta(db_path, config_store.SWITCH_RESYNC_PENDING)
        bakery = self._corner_bakery(db_path)
        assert bookings(db_path)[(bakery, "studio")] == ("booked", "")

        synced = sync(ctx, [payload("m-1")])
        assert synced["status"] == "ok"
        assert synced["switch_resync"]["status"] == "ok"
        assert config_store.get_meta(db_path, config_store.SWITCH_RESYNC_PENDING) is None
        assert bookings(db_path)[(bakery, "studio")] == ("removed", "")
        assert bookings(db_path)[(bakery, "household")][0] == "booked"
        assert "switch_resync" not in sync(ctx, [payload("m-1")])

    def test_a_refused_ledger_is_partial_until_a_sync_books_it(self, ctx, db_path):
        household = ctx.ledgers[1]["path"]
        good = household.read_text()
        household.write_text(good + "2026-01-01 open Assets:Broken\n2026-01-01 open Assets:Broken\n")
        result = switch(ctx, [payload("m-1")])
        assert result["status"] == "partial"
        assert "household" in result["resync"]["failed"]
        assert config_store.get_meta(db_path, config_store.SWITCH_RESYNC_PENDING)

        # Still refused: the marker stays.
        again = sync(ctx, [payload("m-1")])
        assert again["switch_resync"]["status"] == "partial"
        assert config_store.get_meta(db_path, config_store.SWITCH_RESYNC_PENDING)

        household.write_text(good)
        done = sync(ctx, [payload("m-1")])
        assert done["switch_resync"]["status"] == "ok"
        assert config_store.get_meta(db_path, config_store.SWITCH_RESYNC_PENDING) is None
        assert len(ledger_entries(household)) == 5


class TestSwitchKeepsWhatALedgerHolds:
    """Nothing leaves a ledger at the switch unless its new route no longer
    takes it: an entry booked deliberately before the cutover stays, flagged."""

    def _commit(self, ctx, db_path, rows, name="Transactions.csv"):
        from .fullview_export import write_fullview_csv

        staged = intake_ops.stage(ctx, write_fullview_csv(db_path.parent / name, rows))
        intake_ops.commit(ctx, staged["batch_id"], framework_config=None, user_id="alice")

    def test_a_business_ledger_keeps_its_entries_and_flags_them(self, db_path):
        from istota.money.core import intake

        from .fullview_export import Row

        studio_profile(db_path)
        map_card(db_path)
        ctx = make_ctx(db_path)
        config_store.replace_ledger_routes(db_path, [
            {"ledger": "household", "takes": "all"},
            {"ledger": "studio", "takes": "tagged", "tag": "business",
             "default_contra": "Assets:Studio:Checking"},
        ], known_ledgers=["household", "studio"])
        config_store.create_import_account(
            db_path, source=FULLVIEW, source_account=STUDIO_CARD, label="Studio card",
            ledgers={"studio": STUDIO_CONTRA, "household": "Liabilities:Example:Studio"},
            tags=["business"],
        )
        config_store.create_import_account(
            db_path, source=FULLVIEW, source_account=EVERYDAY_FILE_CARD, label="Everyday",
            ledgers={"studio": "Liabilities:Studio:Everyday", "household": HOUSEHOLD_CONTRA},
        )
        self._commit(ctx, db_path, [
            Row("Example Hosting", _fullview_date(days_ago(90)), "Business & services",
                "Software", "EXPENSE", STUDIO_CARD, "-9.00"),
            Row("Example Print Shop", _fullview_date(days_ago(10)), "Shopping", "Office",
                "EXPENSE", EVERYDAY_FILE_CARD, "-40.00"),
        ])
        ids = {r["src_payee"]: r["id"] for r in stored(db_path)}
        config = intake_ops.load_config(ctx, rules=False)
        with get_db(db_path) as conn:
            # The user says the print shop was for the studio.
            intake.reclassify(conn, ids["Example Print Shop"], {"tags": ["business"]}, **config)
        assert bookings(db_path)[(ids["Example Print Shop"], "studio")] == ("booked", "")
        assert bookings(db_path)[(ids["Example Hosting"], "studio")] == ("booked", "")
        studio_before = ctx.ledgers[1]["path"].read_bytes()

        switch(ctx, [payload("m-1")], cutover=date.today().isoformat())

        states = bookings(db_path)
        for name in ("Example Hosting", "Example Print Shop"):
            assert states[(ids[name], "studio")] == ("booked", "before_books_from")
            flagged = next(r for r in stored(db_path) if r["id"] == ids[name])
            assert "held" in json.loads(flagged["review_flags_json"])
        assert ctx.ledgers[1]["path"].read_bytes() == studio_before

    def test_a_single_ledger_user_loses_nothing(self, db_path):
        from .fullview_export import Row

        studio_profile(db_path, name="main", ledger="household")
        map_card(db_path)
        ctx = make_ctx(db_path, ledgers=ledgers(db_path, ("Household",)))
        config_store.create_import_account(
            db_path, source=FULLVIEW, source_account=EVERYDAY_FILE_CARD, label="Everyday",
            ledgers={"household": HOUSEHOLD_CONTRA},
        )
        self._commit(ctx, db_path, [
            Row("Corner Bakery Example", _fullview_date(days_ago(5)), "Food", "Groceries",
                "EXPENSE", EVERYDAY_FILE_CARD, "-12.34"),
            Row("Example Hardware", _fullview_date(days_ago(90)), "Shopping", "Home",
                "EXPENSE", EVERYDAY_FILE_CARD, "-30.00"),
        ])
        before = ctx.ledgers[0]["path"].read_bytes()
        result = switch(ctx, [payload("m-1")], cutover=date.today().isoformat())
        assert result["resync"]["removed"] == 0
        assert {state for (_, ledger), (state, _) in bookings(db_path).items()} == {"booked"}
        assert ctx.ledgers[0]["path"].read_bytes() == before


# -----------------------------------------------------------------------------
# The backfill
# -----------------------------------------------------------------------------

PAGES = "istota.money.core.importers.monarch_api._fetch_all_pages"
SECRETS = {"monarch": {"session_id": "sid", "csrftoken": "csrf"}}


def canned_pages(rows, *, fail_on=None, calls=None):
    """`_fetch_all_pages` over a canned list: the rows dated in the window."""

    async def fetch(_client, start, end):
        if calls is not None:
            calls.append((start.isoformat(), end.isoformat()))
        if fail_on is not None and start.isoformat() == fail_on:
            from istota.money._vendor.monarch_client import MonarchAPIError

            raise MonarchAPIError("rate limited")
        return [r for r in rows if start.isoformat() <= r["date"] <= end.isoformat()]

    return fetch


def backfill(ctx, rows, *, fail_on=None, calls=None, **kwargs):
    with patch(PAGES, side_effect=canned_pages(rows, fail_on=fail_on, calls=calls)):
        return monarch_intake.backfill(ctx, **kwargs)


class TestBackfill:
    @pytest.fixture
    def ctx(self, db_path):
        studio_profile(db_path)
        map_card(db_path)
        ctx = make_ctx(db_path, secrets=SECRETS)
        switch(ctx, [payload("m-now")], cutover=date.today().isoformat())
        return ctx

    ROWS = [
        payload("b-1", when="2025-01-20"),
        payload("b-2", when="2025-02-03", amount=-30.0, merchant="Sample Software Co",
                tags=[INCLUDE_TAG]),
        payload("b-3", when="2025-03-05", amount=-8.0),
    ]

    def _copy(self, ctx):
        return (ctx.ledgers[0]["path"].parent / "backups"
                / f"household.pre-backfill-{date.today().isoformat()}.beancount")

    def test_refused_before_the_switch(self, db_path):
        studio_profile(db_path)
        with pytest.raises(ValueError) as exc:
            backfill(make_ctx(db_path, secrets=SECRETS), self.ROWS, since="2025-01-15")
        assert "switch" in str(exc.value)

    def test_month_by_month_into_household_and_none_into_studio(self, ctx, db_path):
        calls: list = []
        studio_before = ctx.ledgers[1]["path"].read_bytes()
        household_before = ctx.ledgers[0]["path"].read_bytes()
        result = backfill(ctx, self.ROWS, since="2025-01-15", until="2025-03-10", calls=calls)
        assert result["status"] == "ok"
        assert calls == [
            ("2025-01-15", "2025-01-31"), ("2025-02-01", "2025-02-28"),
            ("2025-03-01", "2025-03-10"),
        ]
        assert result["through"] == "2025-03-10"
        assert config_store.get_meta(db_path, "monarch_backfill_through") == "2025-03-10"
        with get_db(db_path) as conn:
            kinds = [r[0] for r in conn.execute(
                "SELECT kind FROM money_import_batches WHERE kind = 'backfill' ORDER BY id"
            )]
        assert kinds == ["backfill"] * 3
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        states = bookings(db_path)
        assert states[(ids["b-2"], "studio")] == ("excluded", "before_books_from")
        assert all(states[(ids[key], "household")][0] == "booked" for key in ("b-1", "b-2", "b-3"))
        assert ctx.ledgers[1]["path"].read_bytes() == studio_before
        assert self._copy(ctx).read_bytes() == household_before

    def test_a_failed_month_stops_and_a_rerun_resumes(self, ctx, db_path):
        first = backfill(ctx, self.ROWS, since="2025-01-15", until="2025-03-10",
                         fail_on="2025-02-01")
        assert first["status"] == "stopped"
        assert first["through"] == "2025-01-31"
        assert "rate limited" in first["error"]
        assert "2025-02" in first["error"]
        assert [r["source_id"] for r in stored(db_path) if r["source_id"].startswith("b-")] == [
            "b-1",
        ]
        original = self._copy(ctx).read_bytes()
        calls: list = []
        second = backfill(ctx, self.ROWS, since="2025-01-15", until="2025-03-10", calls=calls)
        assert second["status"] == "ok"
        assert calls == [("2025-02-01", "2025-02-28"), ("2025-03-01", "2025-03-10")]
        assert self._copy(ctx).read_bytes() == original
        assert sorted(r["source_id"] for r in stored(db_path)
                      if r["source_id"].startswith("b-")) == ["b-1", "b-2", "b-3"]

    def test_an_earlier_since_starts_again(self, ctx, db_path):
        backfill(ctx, self.ROWS, since="2025-02-01", until="2025-03-10")
        calls: list = []
        backfill(ctx, self.ROWS, since="2025-01-15", until="2025-03-10", calls=calls)
        assert calls[0] == ("2025-01-15", "2025-01-31")

    def test_dedups_against_a_regular_sync_and_keeps_identical_rows(self, ctx, db_path):
        when = days_ago(40)
        sync(ctx, [payload("b-same", when=when)])
        twins = [payload("b-twin-1", when=when, amount=-3.0),
                 payload("b-twin-2", when=when, amount=-3.0),
                 payload("b-same", when=when)]
        result = backfill(ctx, twins, since=days_ago(41), until=days_ago(39))
        assert result["status"] == "ok"
        rows = [r for r in stored(db_path) if r["source_id"].startswith("b-")]
        assert sorted(r["source_id"] for r in rows) == ["b-same", "b-twin-1", "b-twin-2"]
        twin_occurrences = sorted(r["occurrence"] for r in rows if "twin" in r["source_id"])
        assert twin_occurrences[1] == twin_occurrences[0] + 1

    def test_today_is_the_callers(self, ctx, db_path):
        theirs = date.today() + timedelta(days=1)
        rows = [payload("b-ahead", when=theirs.isoformat())]
        result = backfill(ctx, rows, since=date.today().isoformat(), today=theirs)
        assert result["until"] == theirs.isoformat()
        assert "b-ahead" in {r["source_id"] for r in stored(db_path)}

    def test_a_busy_lock_stops_before_the_first_month(self, ctx, db_path):
        with intake_ops.import_lock(db_path):
            result = backfill(ctx, self.ROWS, since="2025-01-15", until="2025-03-10")
        assert result["status"] == "stopped"
        assert result["reason"] == "busy"
        assert result["through"] is None
        assert not any(r["source_id"].startswith("b-") for r in stored(db_path))
