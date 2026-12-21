"""`istota-skill money import-accounts`: the model maps an import account (ISSUE-1305).

A Monarch account no import account maps leaves its rows waiting in Review,
flagged `unmapped_account`. These verbs are front ends over the `intake_ops`
calls the web Ledgers page and `istota money import-accounts` make, so the
tests check what the skill adds: the argv, the envelope, `--from-row`, and the
rebook result coming back to the model. The money database and the ledgers
are real files; the Monarch payloads are synthetic.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota.config import MoneyModuleConfig
from istota.money import config_store, intake_ops
from istota.skills.money import main
from tests.support.skill_cli import run_skill_main

from .test_intake import (
    MONARCH,
    OTHER_CARD_ID,
    db_path,  # noqa: F401  (the fixture, used by name)
    detail,
    flags,
    ingest,
    map_monarch,
    monarch_entry,
    monarch_payload,
    monarch_rows,
    ops_ctx,
    row,
    stored,
)

FRAMEWORK = SimpleNamespace(money=MoneyModuleConfig(classifier=False), db_path=None)
OTHER_CONTRA = "Liabilities:Example:Other"


@pytest.fixture
def ctx(db_path):  # noqa: F811
    return ops_ctx(db_path)


@pytest.fixture
def run(ctx):
    def _run(*argv):
        env = {"MONEY_USER": "alice", "ISTOTA_USER_ID": "alice"}
        with patch.dict(os.environ, env, clear=True), \
             patch("istota.config.load_config", return_value=FRAMEWORK), \
             patch("istota.money.resolve_for_user", return_value=ctx):
            result = run_skill_main(main, list(argv))
        body = result.envelope or (json.loads(result.stdout) if result.stdout.strip() else {})
        return body, result.exit_code

    return _run


@pytest.fixture
def waiting(ctx):
    """Two Monarch rows on an account nobody mapped, waiting in Review."""
    map_monarch(ctx.db_path)
    ingest(ctx.db_path, monarch_rows(
        monarch_payload("m-1", account_id=OTHER_CARD_ID, account_name="Other Card"),
        monarch_payload("m-2", account_id=OTHER_CARD_ID, account_name="Other Card",
                        date="2026-12-05", amount=-7.0),
    ))
    ids = {r["source_id"]: r["id"] for r in stored(ctx.db_path)}
    assert all(flags(ctx.db_path, i) == ["unmapped_account"] for i in ids.values())
    return ids


class TestList:
    def test_lists_every_import_account_or_one_source(self, ctx, run):
        map_monarch(ctx.db_path)
        config_store.create_import_account(
            ctx.db_path, source="standard-csv", source_account="Example Card 4821",
            ledgers={"household": OTHER_CONTRA},
        )
        body, code = run("import-accounts", "list")
        assert code == 0, body
        assert {a["source"] for a in body["import_accounts"]} == {MONARCH, "standard-csv"}

        body, code = run("import-accounts", "list", "--source", MONARCH)
        assert code == 0, body
        assert [a["source"] for a in body["import_accounts"]] == [MONARCH]
        assert "business" not in body["import_accounts"][0]


class TestAdd:
    def test_mapping_from_a_waiting_row_books_the_rows_and_says_so(self, ctx, run, waiting):
        body, code = run(
            "import-accounts", "add", "--from-row", str(waiting["m-1"]),
            "--ledger-account", f"household={OTHER_CONTRA}",
        )
        assert code == 0, body
        account = body["import_account"]
        assert (account["source"], account["source_account"]) == (MONARCH, OTHER_CARD_ID)
        assert account["label"] == "Other Card"
        assert account["ledgers"] == {"household": OTHER_CONTRA}
        assert "business" not in account
        assert body["rebook"]["booked"] == 2
        assert body["rebook"]["skipped"] == {}
        for txn_id in waiting.values():
            assert flags(ctx.db_path, txn_id) == []
            monarch_entry(ctx.db_path, "household", txn_id)

    def test_a_row_on_or_after_the_end_date_is_skipped_with_the_reason(
        self, ctx, run, waiting,
    ):
        body, code = run(
            "import-accounts", "add", "--source", MONARCH, "--source-account", OTHER_CARD_ID,
            "--ends-on", "2026-12-05", "--ledger-account", f"household={OTHER_CONTRA}",
        )
        assert code == 0, body
        assert (body["rebook"]["booked"], body["rebook"]["skipped"]) == (1, {"after_end": 1})
        late = waiting["m-2"]
        assert detail(ctx.db_path, late) == {"unmapped_account": {"skipped": "after_end"}}
        assert row(ctx.db_path, late)["skip"] == 1
        monarch_entry(ctx.db_path, "household", waiting["m-1"])

        # Settled for good: moving the end date does not bring it back, and
        # `classify --no-skip` (what skill.md names) does.
        account_id = body["import_account"]["id"]
        body, code = run("import-accounts", "update", "--id", str(account_id), "--ends-on", "")
        assert code == 0, body
        assert body["rebook"]["booked"] == 0
        assert row(ctx.db_path, late)["skip"] == 1
        body, code = run("classify", str(late), "--no-skip")
        assert code == 0, body
        monarch_entry(ctx.db_path, "household", late)

    def test_an_account_mapped_to_no_ledger_is_refused(self, ctx, run, waiting):
        body, code = run("import-accounts", "add", "--from-row", str(waiting["m-1"]))
        assert code == 1
        assert "--ledger-account" in body["error"]
        assert all(flags(ctx.db_path, i) == ["unmapped_account"] for i in waiting.values())

        body, code = run("import-accounts", "add", "--from-row", str(waiting["m-1"]), "--disabled")
        assert code == 0, body
        assert body["rebook"]["skipped"] == {"not_imported": 2}

    def test_a_row_skipped_before_mapping_stays_out_of_the_ledger(self, ctx, run, waiting):
        """What skill.md tells the model to do with a waiting row another
        source already booked: skip it, then map the account."""
        body, code = run("classify", str(waiting["m-2"]), "--skip")
        assert code == 0, body
        body, code = run(
            "import-accounts", "add", "--from-row", str(waiting["m-1"]),
            "--ledger-account", f"household={OTHER_CONTRA}",
        )
        assert code == 0, body
        assert flags(ctx.db_path, waiting["m-2"]) == []
        monarch_entry(ctx.db_path, "household", waiting["m-1"])
        with pytest.raises(AssertionError):
            monarch_entry(ctx.db_path, "household", waiting["m-2"])

    def test_a_busy_import_leaves_the_rows_for_the_next_sync(self, ctx, run, waiting):
        with intake_ops.import_lock(ctx.db_path):
            body, code = run(
                "import-accounts", "add", "--from-row", str(waiting["m-1"]),
                "--ledger-account", f"household={OTHER_CONTRA}",
            )
        assert code == 0, body
        assert body["rebook"] == {"status": "skipped", "reason": "busy"}
        assert flags(ctx.db_path, waiting["m-1"]) == ["unmapped_account"]

    def test_an_unknown_ledger_is_refused_and_nothing_is_stored(self, ctx, run, waiting):
        body, code = run(
            "import-accounts", "add", "--from-row", str(waiting["m-1"]),
            "--ledger-account", f"nowhere={OTHER_CONTRA}",
        )
        assert code == 1
        assert body["status"] == "error"
        assert body["field"].startswith("ledgers")
        stored_accounts = config_store.list_import_accounts(ctx.db_path, source=MONARCH)
        assert OTHER_CARD_ID not in {a["source_account"] for a in stored_accounts}
        assert flags(ctx.db_path, waiting["m-1"]) == ["unmapped_account"]

    def test_the_source_is_never_defaulted(self, ctx, run):
        body, code = run("import-accounts", "add", "--source-account", OTHER_CARD_ID)
        assert code == 1
        assert "--source" in body["error"]
        assert config_store.list_import_accounts(ctx.db_path) == []

    def test_an_unknown_row_is_refused(self, ctx, run):
        body, code = run("import-accounts", "add", "--from-row", "999")
        assert code == 1
        assert body["status"] == "error"

    def test_a_standard_csv_account_keeps_its_currency(self, ctx, run):
        body, code = run(
            "import-accounts", "add", "--source", "standard-csv",
            "--source-account", "PKO 0042", "--currency", "pln",
            "--ledger-account", f"household={OTHER_CONTRA}",
        )
        assert code == 0, body
        account = body["import_account"]
        assert account["currency"] == "PLN"
        (stored_account,) = config_store.list_import_accounts(ctx.db_path, source="standard-csv")
        assert stored_account["currency"] == "PLN"

        body, code = run("import-accounts", "update", "--id", str(account["id"]), "--label", "PKO")
        assert code == 0, body
        assert body["import_account"]["currency"] == "PLN"
        body, code = run("import-accounts", "update", "--id", str(account["id"]), "--currency", "")
        assert code == 0, body
        assert body["import_account"]["currency"] == ""

    def test_a_currency_is_refused_on_another_source_or_when_not_a_code(self, ctx, run, waiting):
        body, code = run(
            "import-accounts", "add", "--from-row", str(waiting["m-1"]), "--currency", "EUR",
            "--ledger-account", f"household={OTHER_CONTRA}",
        )
        assert code == 1
        assert body["field"] == "currency"
        body, code = run(
            "import-accounts", "add", "--source", "standard-csv",
            "--source-account", "PKO 0042", "--currency", "zł",
            "--ledger-account", f"household={OTHER_CONTRA}",
        )
        assert code == 1
        assert body["field"] == "currency"
        assert config_store.list_import_accounts(ctx.db_path, source="standard-csv") == []

    def test_there_is_no_business_flag(self, ctx, run, waiting):
        _body, code = run(
            "import-accounts", "add", "--from-row", str(waiting["m-1"]), "--business",
        )
        assert code == 2


class TestUpdate:
    def test_an_unknown_id_is_refused(self, ctx, run):
        body, code = run("import-accounts", "update", "--id", "999", "--label", "x")
        assert code == 1
        assert body["error"] == "no import account with id 999"

    def test_ledger_accounts_merge_and_clear_one_ledger_at_a_time(self, ctx, run):
        account = config_store.create_import_account(
            ctx.db_path, source=MONARCH, source_account=OTHER_CARD_ID,
            ledgers={"household": OTHER_CONTRA},
        )
        body, code = run(
            "import-accounts", "update", "--id", str(account["id"]),
            "--ledger-account", "studio=Liabilities:Example:Studio",
        )
        assert code == 0, body
        assert body["import_account"]["ledgers"] == {
            "household": OTHER_CONTRA, "studio": "Liabilities:Example:Studio",
        }
        body, code = run(
            "import-accounts", "update", "--id", str(account["id"]),
            "--clear-ledger-account", "studio", "--disabled",
        )
        assert code == 0, body
        assert body["import_account"]["ledgers"] == {"household": OTHER_CONTRA}
        assert body["import_account"]["enabled"] is False

    def test_renaming_onto_the_waiting_account_books_its_rows(self, ctx, run, waiting):
        account = config_store.create_import_account(
            ctx.db_path, source=MONARCH, source_account="160000000000000909",
            ledgers={"household": OTHER_CONTRA},
        )
        body, code = run(
            "import-accounts", "update", "--id", str(account["id"]),
            "--source-account", OTHER_CARD_ID,
        )
        assert code == 0, body
        assert body["state"] == "updated"
        assert body["rebook"]["booked"] == 2


STUDIO_CONTRA = "Liabilities:Example:Studio"


def route_studio_on(path, tag):
    config_store.create_tag(path, name=tag)
    config_store.replace_ledger_routes(path, [
        {"ledger": "household", "takes": "all"},
        {"ledger": "studio", "takes": "tagged", "tag": tag, "default_contra": STUDIO_CONTRA},
    ], known_ledgers=["household", "studio"])


class TestTags:
    """#1304's tags option: the tags the account's rule adds to every row."""

    def test_answers_carry_tags_and_no_business_key(self, ctx, run, waiting):
        body, code = run(
            "import-accounts", "add", "--from-row", str(waiting["m-1"]),
            "--ledger-account", f"household={OTHER_CONTRA}", "--tag", "Studio",
        )
        assert code == 0, body
        assert body["import_account"]["tags"] == ["studio"]
        assert "business" not in body["import_account"]
        listed, code = run("import-accounts", "list")
        assert code == 0, listed
        by_account = {a["source_account"]: a["tags"] for a in listed["import_accounts"]}
        assert by_account[OTHER_CARD_ID] == ["studio"]

    def test_the_answer_says_which_ledgers_a_tag_books_into(self, ctx, run):
        route_studio_on(ctx.db_path, "studio")
        body, code = run(
            "import-accounts", "add", "--source", MONARCH, "--source-account", OTHER_CARD_ID,
            "--ledger-account", f"household={OTHER_CONTRA}",
            "--tag", "studio", "--tag", "travel",
        )
        assert code == 0, body
        assert body["tag_routing"] == {"books": ["studio"], "unrouted": ["travel"]}

    def test_update_replaces_the_tags_and_no_tags_clears_them(self, ctx, run):
        account = config_store.create_import_account(
            ctx.db_path, source=MONARCH, source_account=OTHER_CARD_ID,
            ledgers={"household": OTHER_CONTRA}, tags=["studio", "travel"],
        )
        body, code = run("import-accounts", "update", "--id", str(account["id"]), "--label", "x")
        assert code == 0, body
        assert body["import_account"]["tags"] == ["studio", "travel"]
        body, code = run("import-accounts", "update", "--id", str(account["id"]), "--tag", "gear")
        assert code == 0, body
        assert body["import_account"]["tags"] == ["gear"]
        body, code = run("import-accounts", "update", "--id", str(account["id"]), "--no-tags")
        assert code == 0, body
        assert body["import_account"]["tags"] == []
        assert body["tag_routing"] == {"books": [], "unrouted": []}

    def test_a_bad_tag_is_refused_with_its_field(self, ctx, run):
        body, code = run(
            "import-accounts", "add", "--source", MONARCH, "--source-account", OTHER_CARD_ID,
            "--ledger-account", f"household={OTHER_CONTRA}", "--tag", "has space",
        )
        assert code == 1
        assert body["field"].startswith("tags")
        assert config_store.list_import_accounts(ctx.db_path) == []

    def test_waiting_rows_reach_the_tagged_ledger_on_save(self, ctx, run, waiting):
        """ISSUE-1309: the rows already waiting are classified again when the
        account is saved, so the account's own tag rule reaches them."""
        route_studio_on(ctx.db_path, "studio")
        body, code = run(
            "import-accounts", "add", "--from-row", str(waiting["m-1"]),
            "--ledger-account", f"household={OTHER_CONTRA}",
            "--ledger-account", f"studio={STUDIO_CONTRA}", "--tag", "studio",
        )
        assert code == 0, body
        assert body["rebook"]["booked"] == 2
        for txn_id in waiting.values():
            monarch_entry(ctx.db_path, "household", txn_id)
            monarch_entry(ctx.db_path, "studio", txn_id)
