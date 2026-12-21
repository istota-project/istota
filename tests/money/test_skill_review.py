"""The Review page's actions on the model's surface, `istota-skill money`.

Each verb is a front end over the `intake_ops` call the web route makes, so
these tests check what the skill adds: the argv, the envelope, the dry run
before a write that is hard to take back, and that the result the page would
show is the result the skill shows. The rows come from synthetic Fidelity Full
View exports; the money database and both ledgers are real files.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota.config import MoneyModuleConfig
from istota.money import intake_ops
from istota.money.core import intake
from istota.money.db import get_db
from istota.skills.money import main
from tests.support.skill_cli import run_skill_main

from .fullview_export import Row, fullview_csv
from .test_routes_import import (
    BUSINESS_CONTRA,
    EVERYDAY,
    bookings,
    coffee,
    ledger_text,
    make_ctx,
    make_framework,
    map_everyday,
    mystery,
    software,
    software_rule,
    stored,
)

CLASSIFIER_OFF = SimpleNamespace(money=MoneyModuleConfig(classifier=False), db_path=None)


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    """The route tests' user: two ledgers, household takes all, studio takes #business."""
    return make_ctx(tmp_path, monkeypatch)


@pytest.fixture
def framework(tmp_path):
    """An istota config with the classifier on and a framework DB for its queue."""
    return make_framework(tmp_path)


@pytest.fixture
def commit(ctx, tmp_path):
    """Import rows as a committed file batch; returns the batch id."""
    counter = iter(range(1, 1000))

    def _commit(rows):
        path = tmp_path / f"export-{next(counter)}.csv"
        path.write_text(fullview_csv(rows))
        staged = intake_ops.stage(ctx, path)
        intake_ops.commit(
            ctx, staged["batch_id"], framework_config=CLASSIFIER_OFF, user_id="alice",
        )
        return staged["batch_id"]

    return _commit


def _skill(ctx, framework_config):
    def _run(*argv):
        env = {"MONEY_USER": "alice", "ISTOTA_USER_ID": "alice"}
        with patch.dict(os.environ, env, clear=True), \
             patch("istota.config.load_config", return_value=framework_config), \
             patch("istota.money.resolve_for_user", return_value=ctx):
            result = run_skill_main(main, list(argv))
        # An argparse refusal prints usage to stderr and nothing to stdout.
        body = result.envelope or (json.loads(result.stdout) if result.stdout.strip() else {})
        return body, result.exit_code

    return _run


@pytest.fixture
def run(ctx):
    return _skill(ctx, CLASSIFIER_OFF)


def _hold_for_the_model(ctx, ids):
    """As the classifier leaves a row: its tag, no rule's, so the tagged ledger holds it."""
    with get_db(ctx.db_path) as conn:
        conn.execute(
            "UPDATE money_transactions SET tags_json = '[\"business\"]', class_method = 'model'"
        )
        conn.commit()
        intake.sync_rows(conn, ids, **intake_ops._booking_config(intake_ops.load_config(ctx)))
    assert all(bookings(ctx, i)["studio"]["state"] == "held" for i in ids)


class TestReadVerbs:
    def test_summary_counts_each_flag(self, ctx, commit, run):
        map_everyday(ctx)
        commit([mystery(), mystery("Dec-05-2026")])
        body, code = run("review", "summary")
        assert code == 0, body
        assert body["counts"]["uncategorized"] == 2
        assert body["counts"]["total"] == 2

    def test_show_is_one_row_with_its_bookings(self, ctx, commit, run):
        map_everyday(ctx)
        commit([mystery()])
        txn_id = stored(ctx)[0]["id"]
        body, code = run("review", "show", str(txn_id))
        assert code == 0, body
        assert body["transaction"]["id"] == txn_id
        assert body["transaction"]["bookings"][0]["ledger"] == "household"

    def test_show_an_unknown_row_is_an_error(self, run):
        body, code = run("review", "show", "999")
        assert code == 1
        assert "999" in body["error"]

    def test_list_narrows_by_ledger_and_pages(self, ctx, commit, run):
        map_everyday(ctx)
        software_rule(ctx)
        commit([mystery(), software()])
        body, code = run("review", "list", "--ledger", "studio")
        assert code == 0, body
        assert [r["description"] for r in body["transactions"]] == ["Sample Software Co"]
        body, _ = run("review", "list", "--limit", "1", "--offset", "1")
        assert len(body["transactions"]) == 1
        assert body["total"] == 2


class TestAccept:
    def test_accept_several_rows_releases_the_models_hold(self, ctx, commit, run):
        map_everyday(ctx)
        commit([mystery(), mystery("Dec-05-2026")])
        ids = [row["id"] for row in stored(ctx)]
        _hold_for_the_model(ctx, ids)

        body, code = run("review", "accept", *map(str, ids))

        assert code == 0, body
        assert body["booking"]["appended"] == 2
        assert [r["id"] for r in body["transactions"]] == ids
        assert all(bookings(ctx, i)["studio"]["state"] == "booked" for i in ids)
        assert all(row["confirmed_at"] is not None for row in stored(ctx))
        assert BUSINESS_CONTRA in ledger_text(ctx, "studio")

    def test_a_bulk_answer_is_compact(self, ctx, commit, run):
        """Twenty rows of the page's full view would flood a chat reply."""
        map_everyday(ctx)
        commit([mystery()])
        txn_id = stored(ctx)[0]["id"]
        body, code = run("review", "accept", str(txn_id))
        assert code == 0, body
        (row,) = body["transactions"]
        assert row["review_flags"] == []
        assert {"raw_json", "model", "review_detail", "duplicate_of"}.isdisjoint(row)
        (booking,) = row["bookings"]
        assert set(booking) == {"ledger", "state", "posting_account", "reason"}
        assert (booking["ledger"], booking["state"], booking["reason"]) == (
            "household", "booked", "",
        )
        # The same shape a sync's `booked` list uses, plus the category.
        assert set(row) == {
            "id", "batch_id", "date", "payee", "description", "amount", "currency",
            "account", "tags", "review_flags", "bookings", "category_label",
        }

    def test_an_unknown_id_changes_no_row(self, ctx, commit, run):
        map_everyday(ctx)
        commit([mystery()])
        txn_id = stored(ctx)[0]["id"]
        body, code = run("review", "accept", str(txn_id), "999")
        assert code == 1
        assert "999" in body["error"]
        assert stored(ctx)[0]["confirmed_at"] is None


class TestLedgerRelease:
    @pytest.fixture
    def held(self, ctx, commit):
        map_everyday(ctx)
        commit([mystery(), mystery("Dec-05-2026")])
        ids = [row["id"] for row in stored(ctx)]
        _hold_for_the_model(ctx, ids)
        return ids

    def test_book_into(self, ctx, run, held):
        body, code = run("review", "book-into", *map(str, held), "--ledger", "studio")
        assert code == 0, body
        assert body["booking"]["appended"] == 2
        assert all(bookings(ctx, i)["studio"]["state"] == "booked" for i in held)

    def test_leave_out(self, ctx, run, held):
        body, code = run("review", "leave-out", *map(str, held), "--ledger", "studio")
        assert code == 0, body
        assert body["booking"]["removed"] == 2
        assert all(json.loads(r["skip_ledgers_json"]) == ["studio"] for r in stored(ctx))

    def test_a_ledger_the_row_does_not_route_into_is_refused(self, ctx, run, held):
        body, code = run("review", "book-into", str(held[0]), "--ledger", "elsewhere")
        assert code == 1
        assert "elsewhere" in body["error"]
        assert bookings(ctx, held[0])["studio"]["state"] == "held"

    def test_the_ledger_is_required(self, run, held):
        _, code = run("review", "book-into", str(held[0]))
        assert code != 0


class TestDuplicate:
    @pytest.fixture
    def duplicate(self, ctx, commit):
        map_everyday(ctx)
        commit([coffee()])
        commit([Row("Riverside Coffee Co", "Dec-03-2026", "Food",
                    "Restaurants, convenience & coffee", "EXPENSE", EVERYDAY, "-4.50")])
        row = stored(ctx)[1]
        assert json.loads(row["review_flags_json"]) == ["possible_duplicate"]
        return row["id"]

    def test_book_it(self, ctx, run, duplicate):
        body, code = run("review", "duplicate", str(duplicate), "--decision", "book")
        assert code == 0, body
        assert body["transaction"]["review_flags"] == []
        assert bookings(ctx, duplicate)["household"]["state"] == "booked"

    def test_discard_it(self, ctx, run, duplicate):
        body, code = run("review", "duplicate", str(duplicate), "--decision", "discard")
        assert code == 0, body
        assert body["transaction"]["skip"] is True
        assert ledger_text(ctx, "household").count("import-ref:") == 1

    def test_a_row_that_is_not_a_duplicate_is_refused(self, ctx, run, duplicate):
        first = stored(ctx)[0]["id"]
        body, code = run("review", "duplicate", str(first), "--decision", "book")
        assert code == 1
        assert body["status"] == "error"

    def test_an_unknown_decision_is_refused_by_the_parser(self, run, duplicate):
        _, code = run("review", "duplicate", str(duplicate), "--decision", "maybe")
        assert code != 0


class TestReset:
    def test_reset_to_rules_drops_the_users_classification(self, ctx, commit, run):
        map_everyday(ctx)
        software_rule(ctx)
        commit([software()])
        txn_id = stored(ctx)[0]["id"]
        run("classify", str(txn_id), "--payee", "Mine", "--tags", "")
        body, code = run("review", "reset", str(txn_id), "--to", "rules")
        assert code == 0, body
        row = body["transaction"]
        assert (row["class_method"], row["payee"], row["tags"]) == (
            "rule", "Sample Software", ["business"],
        )

    def test_reset_to_ledger_books_again_an_entry_deleted_by_hand(self, ctx, commit, run):
        map_everyday(ctx)
        commit([mystery()])
        txn_id = stored(ctx)[0]["id"]
        household = ctx.data_dir / "ledgers" / "household.beancount"
        household.write_text('option "title" "household"\noption "operating_currency" "USD"\n')
        run("classify", str(txn_id), "--payee", "Renamed")
        assert bookings(ctx, txn_id)["household"]["state"] == "diverged"
        body, code = run("review", "reset", str(txn_id), "--to", "ledger")
        assert code == 0, body
        assert bookings(ctx, txn_id)["household"]["state"] == "booked"
        assert household.read_text().count("import-ref:") == 1


class TestClassifyDryRun:
    def test_dry_run_shows_each_ledgers_entry_and_writes_nothing(self, ctx, commit, run):
        map_everyday(ctx)
        commit([mystery()])
        txn_id = stored(ctx)[0]["id"]
        before = (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx))
        body, code = run(
            "classify", str(txn_id), "--tags", "business", "--payee", "Unlisted", "--dry-run",
        )
        assert code == 0, body
        by_ledger = {entry["ledger"]: entry for entry in body["ledgers"]}
        assert by_ledger["studio"]["action"] == "append"
        assert body["classification"]["tags"] == ["business"]
        assert (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx)) == before


class TestClassifySplit:
    BUSINESS_HALF = [{"percent": "50", "tags": ["business"]}, {"rest": True}]

    @pytest.fixture
    def txn_id(self, ctx, commit):
        map_everyday(ctx)
        commit([mystery()])
        return stored(ctx)[0]["id"]

    def test_dry_run_shows_the_share_then_the_write_books_it(self, ctx, run, txn_id):
        before = (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx))
        argv = ("classify", str(txn_id), "--split", "50%;tags=business", "--split", "rest")

        body, code = run(*argv, "--dry-run")

        assert code == 0, body
        assert body["classification"]["splits"] == self.BUSINESS_HALF
        by_ledger = {entry["ledger"]: entry for entry in body["ledgers"]}
        assert by_ledger["studio"]["action"] == "append"
        assert "3.50 USD" in by_ledger["studio"]["entry"]
        assert (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx)) == before

        body, code = run(*argv)

        assert code == 0, body
        assert body["transaction"]["splits"] == self.BUSINESS_HALF
        assert body["transaction"]["class_method"] == "user"
        assert bookings(ctx, txn_id)["studio"]["state"] == "booked"
        assert 'full-amount: "7.00 USD"' in ledger_text(ctx, "studio")

    def test_a_part_names_its_category_by_label(self, ctx, run, txn_id):
        from istota.money import config_store

        supplies = config_store.create_category(
            ctx.db_path, name="Supplies", group_name="Studio", kind="expense",
            account="Expenses:Studio:Supplies",
        )
        body, code = run(
            "classify", str(txn_id),
            "--split", "2.00;category=studio > supplies", "--split", "rest",
        )
        assert code == 0, body
        assert body["transaction"]["splits"] == [
            {"amount": "2.00", "category_id": supplies["id"]}, {"rest": True},
        ]
        assert "Expenses:Studio:Supplies  2.00 USD" in ledger_text(ctx, "household")

    def test_no_split_books_the_whole_amount_again(self, ctx, run, txn_id):
        run("classify", str(txn_id), "--split", "50%;tags=business", "--split", "rest")

        body, code = run("classify", str(txn_id), "--no-split")

        assert code == 0, body
        assert body["transaction"]["splits"] == []
        assert body["booking"]["removed"] == 1

    @pytest.mark.parametrize("parts, message", [
        (["50%;tags=business"], "--split: a split needs at least two parts"),
        (["9.00;tags=business", "rest"],
         "--split 1: the fixed amounts add up to more than the transaction"),
        (["50%;tags=business", "rest;colour=Secret"], "--split 2: after the share"),
        (["50%;tags=nope", "rest"], "--split 1: "),
    ])
    def test_a_refusal_names_the_split_and_writes_nothing(self, ctx, run, txn_id, parts, message):
        before = (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx))
        argv = ["classify", str(txn_id)]
        for part in parts:
            argv += ["--split", part]

        body, code = run(*argv)

        assert code == 1
        assert body["status"] == "error"
        assert body["error"].startswith(message)
        assert "Secret" not in body["error"]
        assert (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx)) == before

    def test_a_stored_split_that_does_not_fit_names_the_flags_that_change_it(
        self, ctx, run, txn_id,
    ):
        import sqlite3

        # A rule's fixed part larger than the 7.00 row, as a later import leaves it.
        with sqlite3.connect(ctx.db_path) as conn:
            conn.execute(
                "UPDATE money_transactions SET splits_json = ? WHERE id = ?",
                (json.dumps([{"amount": "9.00", "tags": ["business"]}, {"rest": True}]), txn_id),
            )

        body, code = run("classify", str(txn_id), "--payee", "Corner shop")

        assert code == 1, body
        assert "--split 1" not in body["error"]
        assert "--no-split" in body["error"]

        body, code = run("classify", str(txn_id), "--payee", "Corner shop", "--no-split")

        assert code == 0, body

    def test_split_and_no_split_together_are_refused(self, run, txn_id):
        _body, code = run("classify", str(txn_id), "--split", "rest", "--no-split")
        assert code == 2


class TestClassifyAgain:
    def test_refused_while_the_classifier_is_off(self, run):
        body, code = run("review", "classify-again")
        assert code == 1
        assert "classifier" in body["error"]

    def test_failed_rows_go_back_to_pending(self, ctx, commit, framework):
        from istota import db as framework_db

        map_everyday(ctx)
        batch_id = commit([mystery()])
        with get_db(ctx.db_path) as conn:
            conn.execute("UPDATE money_transactions SET model_state = 'failed'")
            conn.execute("UPDATE money_import_batches SET model_state = 'failed'")
            conn.commit()
        with framework_db.get_db(framework.db_path) as conn:
            conn.execute("DELETE FROM shared_kv WHERE namespace = '_money_classify'")

        body, code = _skill(ctx, framework)("review", "classify-again")

        assert code == 0, body
        assert (body["requeued"], body["batches"], body["queued"]) == (1, [batch_id], 1)
        assert stored(ctx)[0]["model_state"] == "pending"


class TestApplyRule:
    def test_without_confirm_it_is_a_dry_run(self, ctx, commit, run):
        map_everyday(ctx)
        commit([software()])
        rule = software_rule(ctx)
        body, code = run("transaction-rules", "apply", "--id", str(rule["id"]))
        assert code == 0, body
        assert (body["dry_run"], body["in_scope"], body["changed"]) == (True, 1, 1)
        assert stored(ctx)[0]["payee"] is None

    def test_confirm_with_the_token_applies_it(self, ctx, commit, run):
        map_everyday(ctx)
        commit([software()])
        rule = software_rule(ctx)
        dry, _ = run("transaction-rules", "apply", "--id", str(rule["id"]))
        body, code = run(
            "transaction-rules", "apply", "--id", str(rule["id"]), "--confirm", dry["token"],
        )
        assert code == 0, body
        assert body["booking"]["appended"] == 1
        assert stored(ctx)[0]["payee"] == "Sample Software"

    def test_a_stale_token_is_an_error_and_applies_nothing(self, ctx, commit, run):
        map_everyday(ctx)
        commit([software()])
        rule = software_rule(ctx)
        body, code = run(
            "transaction-rules", "apply", "--id", str(rule["id"]), "--confirm", "0" * 32,
        )
        assert code == 1
        assert "preview" in body["error"]
        assert stored(ctx)[0]["payee"] is None

    def test_an_unknown_rule_is_an_error(self, run):
        body, code = run("transaction-rules", "apply", "--id", "9999")
        assert code == 1
        assert "9999" in body["error"]


class TestImportBatches:
    def test_list_and_show(self, ctx, commit, run):
        map_everyday(ctx)
        batch_id = commit([mystery()])
        body, code = run("import-batch", "list")
        assert code == 0, body
        assert [b["id"] for b in body["batches"]] == [batch_id]
        body, code = run("import-batch", "show", str(batch_id))
        assert code == 0, body
        assert body["batch"]["state"] == "committed"

    def test_show_rows_lists_every_row_flagged_or_not_and_pages(self, ctx, commit, run):
        map_everyday(ctx)
        batch_id = commit([mystery(), mystery("Dec-05-2026"), mystery("Dec-06-2026")])
        newest = stored(ctx)[-1]["id"]
        body, code = run("review", "accept", str(newest))
        assert code == 0, body
        # Review lists only the rows still flagged; the batch's rows are all of them.
        body, _ = run("review", "list", "--batch", str(batch_id))
        assert newest not in [r["id"] for r in body["transactions"]]
        body, code = run("import-batch", "show", str(batch_id), "--rows", "--limit", "2")
        assert code == 0, body
        assert body["batch"]["id"] == batch_id
        assert (body["total"], body["limit"], body["offset"]) == (3, 2, 0)
        first = body["rows"][0]
        assert first["id"] == newest
        assert first["review_flags"] == []
        assert [b["ledger"] for b in first["bookings"]] == ["household"]
        body, _ = run("import-batch", "show", str(batch_id), "--rows", "--offset", "2")
        assert len(body["rows"]) == 1

    def test_show_without_rows_lists_none(self, ctx, commit, run):
        map_everyday(ctx)
        batch_id = commit([mystery()])
        body, _ = run("import-batch", "show", str(batch_id))
        assert "rows" not in body

    def test_undo_without_yes_changes_nothing(self, ctx, commit, run):
        map_everyday(ctx)
        batch_id = commit([mystery()])
        body, code = run("import-batch", "undo", str(batch_id))
        assert code == 0, body
        assert body["undone"] is False
        assert body["batch"]["state"] == "committed"
        assert "--yes" in body["next"]
        assert len(stored(ctx)) == 1
        assert "import-ref:" in ledger_text(ctx, "household")

    def test_undo_with_yes_takes_the_batch_out(self, ctx, commit, run):
        map_everyday(ctx)
        batch_id = commit([mystery()])
        body, code = run("import-batch", "undo", str(batch_id), "--yes")
        assert code == 0, body
        assert body["undone"] is True
        assert body["result"]["state"] == "undone"
        assert stored(ctx) == []
        assert "import-ref:" not in ledger_text(ctx, "household")

    def test_undo_while_another_import_runs_is_a_clean_error(self, ctx, commit, run):
        map_everyday(ctx)
        batch_id = commit([mystery()])
        with intake_ops.import_lock(ctx.db_path):
            body, code = run("import-batch", "undo", str(batch_id), "--yes")
        assert code == 1
        assert body == {"status": "error", "error": "another import is running for this user"}
        assert len(stored(ctx)) == 1

    def test_retry(self, ctx, commit, run):
        map_everyday(ctx)
        batch_id = commit([mystery()])
        body, code = run("import-batch", "retry", str(batch_id))
        assert code == 0, body
        assert body["batch"]["id"] == batch_id
        assert "booking" in body

    def test_an_unknown_batch_is_an_error(self, run):
        body, code = run("import-batch", "show", "999")
        assert code == 1
        assert "999" in body["error"]
