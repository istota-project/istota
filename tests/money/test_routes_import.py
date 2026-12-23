"""The transaction import over HTTP: staging, commit, undo, review and reclassify.

Every file is a synthetic Fidelity Full View export from
`tests/money/fullview_export.py`; merchants, accounts and figures are
invented. The money database and the two ledgers are real files, so each
commit and reclassify runs bean-check on what it writes.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from istota import db as framework_db
from istota.config import Config, UserConfig
from istota.money import config_store, intake_ops
from istota.money.cli import UserContext
from istota.money.core import intake
from istota.money.db import get_db, init_db
from istota.money.routes import get_user_config, require_auth, router, verify_origin

from .fullview_export import Row, fullview_csv

API = "/api/money"
SOURCE = "fidelity-fullview-csv"
EVERYDAY = "Everyday Card (Example Bank)"
STUDIO_CARD = "Studio Card (Other Bank)"
HOUSEHOLD_CONTRA = "Liabilities:Example:Everyday"
BUSINESS_CONTRA = "Equity:Owner-Contributions"
LEDGER_TEXT = 'option "title" "{name}"\noption "operating_currency" "USD"\n'


def coffee(date="Dec-02-2026", amount="-4.50", account=EVERYDAY):
    return Row("Riverside Coffee", date, "Food", "Restaurants, convenience & coffee",
               "EXPENSE", account, amount)


def software(date="Dec-03-2026", account=EVERYDAY):
    return Row("Sample Software Co", date, "Business", "Software", "EXPENSE", account, "-21.00")


def mystery(date="Dec-04-2026"):
    return Row("Unlisted Vendor", date, "Uncharted", "Nothing Known", "EXPENSE",
               EVERYDAY, "-7.00")


@pytest.fixture
def ctx(tmp_path, monkeypatch) -> UserContext:
    return make_ctx(tmp_path, monkeypatch)


def make_ctx(tmp_path, monkeypatch) -> UserContext:
    """Two real ledgers: household takes everything, studio takes `#business`."""
    monkeypatch.setenv("ISTOTA_MONEY_SKIP_DEFAULT_SEED", "1")
    data_dir = tmp_path / "money"
    db_path = data_dir / "data" / "money.db"
    db_path.parent.mkdir(parents=True)
    config_store.init_db(db_path)
    init_db(db_path)
    folder = data_dir / "ledgers"
    folder.mkdir()
    ledgers = []
    for name in ("household", "studio"):
        path = folder / f"{name}.beancount"
        path.write_text(LEDGER_TEXT.format(name=name))
        ledgers.append({"name": name, "path": path})
    config_store.replace_ledger_routes(db_path, [
        {"ledger": "household", "takes": "all"},
        {"ledger": "studio", "takes": "tagged", "tag": "business",
         "default_contra": BUSINESS_CONTRA, "hold_model_routing": True},
    ], known_ledgers=["household", "studio"])
    return UserContext(data_dir=data_dir, ledgers=ledgers, db_path=db_path)


@pytest.fixture
def framework(tmp_path):
    return make_framework(tmp_path)


def make_framework(tmp_path) -> Config:
    """The istota config the routes read the classifier switch and the
    request queue from; the classifier is on by default."""
    cfg = Config(
        workspace_path=tmp_path, users={"alice": UserConfig()}, bot_name="Istota",
        db_path=tmp_path / "istota.db",
    )
    framework_db.init_db(cfg.db_path)
    return cfg


def _app(ctx, framework=None) -> FastAPI:
    app = FastAPI()
    app.include_router(router, prefix=API)
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_config] = lambda: ctx
    app.state.istota_config = framework
    return app


@pytest.fixture
def client(ctx) -> TestClient:
    return TestClient(_app(ctx))


def map_everyday(ctx):
    return config_store.create_import_account(
        ctx.db_path, source=SOURCE, source_account=EVERYDAY, label="Everyday card",
        ledgers={"household": HOUSEHOLD_CONTRA},
    )


def software_rule(ctx):
    return config_store.create_transaction_rule(
        ctx.db_path, source=SOURCE,
        conditions=[{"field": "description", "op": "contains", "value": "SOFTWARE CO"}],
        actions=[{"type": "rename", "payee": "Sample Software"},
                 {"type": "tags", "add": ["business"]}],
    )


def upload(client, rows, name="Transactions.csv", **params):
    return client.post(
        f"{API}/transactions/import", params=params,
        files={"file": (name, fullview_csv(rows).encode(), "text/csv")},
    )


def stage_and_commit(client, rows, **body):
    staged = upload(client, rows)
    assert staged.status_code == 200, staged.text
    batch_id = staged.json()["batch_id"]
    resp = client.post(f"{API}/transactions/import/{batch_id}/commit", json=body)
    assert resp.status_code == 200, resp.text
    return batch_id, resp.json()


def ledger_text(ctx, name):
    return (ctx.data_dir / "ledgers" / f"{name}.beancount").read_text()


def stored(ctx):
    with get_db(ctx.db_path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM money_transactions ORDER BY id")]


def bookings(ctx, txn_id):
    with get_db(ctx.db_path) as conn:
        return {
            r["ledger"]: dict(r) for r in conn.execute(
                "SELECT * FROM money_bookings WHERE transaction_id = ?", (txn_id,),
            )
        }


class TestStaging:
    def test_upload_stages_and_previews_without_writing(self, ctx, client):
        before = {name: ledger_text(ctx, name) for name in ("household", "studio")}
        resp = upload(client, [coffee(), mystery()])
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "ok"
        assert body["batch"]["state"] == "staged"
        assert body["batch"]["source_label"] == "Fidelity Full View"
        preview = body["preview"]
        assert preview["filename"] == "Transactions.csv"
        assert preview["counts"]["unmapped"] == 2
        assert preview["unmapped_accounts"][0]["source_account"] == EVERYDAY
        assert stored(ctx) == []
        assert {name: ledger_text(ctx, name) for name in before} == before

    def test_get_answers_the_preview_of_a_staged_batch(self, ctx, client):
        map_everyday(ctx)
        batch_id = upload(client, [coffee()]).json()["batch_id"]
        body = client.get(f"{API}/transactions/import/{batch_id}").json()
        assert body["batch"]["state"] == "staged"
        assert body["preview"]["counts"]["new"] == 1
        assert [row["ledgers"] for row in body["preview"]["rows"]] == [
            [{"ledger": "household", "held": False, "state": "book", "reason": ""}],
        ]

    def test_a_bank_csv_with_conversion_off_is_422(self, client):
        resp = client.post(
            f"{API}/transactions/import",
            files={"file": ("x.csv", b"a,b,c\n1,2,3\n", "text/csv")},
        )
        assert resp.status_code == 422
        assert resp.json()["error"].startswith("Statement conversion is turned off")
        assert resp.json()["needs_model"] is True

    def test_a_file_nothing_reads_is_422(self, client):
        resp = client.post(
            f"{API}/transactions/import",
            files={"file": ("x.csv", bytes(range(256)) * 4, "text/csv")},
        )
        assert resp.status_code == 422
        assert resp.json()["error"].startswith("Not a file Istota can read")
        assert "needs_model" not in resp.json()

    def test_a_named_source_that_does_not_read_the_file_is_400(self, client):
        resp = client.post(
            f"{API}/transactions/import", params={"source": SOURCE},
            files={"file": ("x.csv", b"a,b,c\n1,2,3\n", "text/csv")},
        )
        assert resp.status_code == 400

    def test_an_empty_upload_is_400(self, client):
        resp = client.post(
            f"{API}/transactions/import", files={"file": ("x.csv", b"", "text/csv")},
        )
        assert resp.status_code == 400

    def test_an_upload_over_the_cap_is_413_and_stages_nothing(self, ctx, client, monkeypatch):
        from istota.money import routes

        monkeypatch.setattr(routes, "TRANSACTION_IMPORT_MAX_BYTES", 128)
        resp = upload(client, [coffee(), mystery()])
        assert resp.status_code == 413, resp.text
        with get_db(ctx.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM money_import_batches").fetchone()[0] == 0

    def test_an_unknown_batch_is_404(self, client):
        assert client.get(f"{API}/transactions/import/999").status_code == 404


class TestCommit:
    def test_commit_maps_accounts_and_books(self, ctx, client):
        batch_id = upload(client, [coffee(), mystery()]).json()["batch_id"]
        resp = client.post(
            f"{API}/transactions/import/{batch_id}/commit",
            json={"account_mappings": [{
                "source_account": EVERYDAY, "label": "Everyday card",
                "ledgers": {"household": HOUSEHOLD_CONTRA},
            }]},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["result"]["inserted"] == 2
        assert body["result"]["booking"]["appended"] == 2
        assert body["batch"]["state"] == "committed"
        assert body["classifier_queued"] is False
        assert len(body["mapped_accounts"]) == 1
        assert config_store.list_import_accounts(ctx.db_path)[0]["label"] == "Everyday card"
        text = ledger_text(ctx, "household")
        assert text.count('import-ref: "fidelity-fullview-csv:') == 2
        assert HOUSEHOLD_CONTRA in text

        after = client.get(f"{API}/transactions/import/{batch_id}").json()
        assert after["preview"] is None
        assert after["batch"]["counts"]["inserted"] == 2

    def test_commit_with_accounts_unmapped_is_409_listing_them(self, ctx, client):
        batch_id = upload(client, [coffee()]).json()["batch_id"]
        resp = client.post(f"{API}/transactions/import/{batch_id}/commit", json={})
        assert resp.status_code == 409
        assert resp.json()["unmapped_accounts"] == [EVERYDAY]
        assert stored(ctx) == []

    def test_a_bad_mapping_is_400_with_its_field(self, ctx, client):
        batch_id = upload(client, [coffee()]).json()["batch_id"]
        resp = client.post(
            f"{API}/transactions/import/{batch_id}/commit",
            json={"account_mappings": [{"source_account": EVERYDAY,
                                        "ledgers": {"household": "not an account"}}]},
        )
        assert resp.status_code == 400
        assert resp.json()["field"].startswith("account_mappings[0].")
        assert stored(ctx) == []

    def test_a_second_import_while_one_runs_is_409(self, ctx, client):
        map_everyday(ctx)
        batch_id = upload(client, [coffee()]).json()["batch_id"]
        with intake_ops.import_lock(ctx.db_path):
            resp = client.post(f"{API}/transactions/import/{batch_id}/commit", json={})
        assert resp.status_code == 409
        assert resp.json()["busy"] is True
        assert stored(ctx) == []

    def test_a_staged_import_is_discarded_while_another_runs(self, ctx, client):
        map_everyday(ctx)
        batch_id = upload(client, [coffee()]).json()["batch_id"]
        with intake_ops.import_lock(ctx.db_path):
            resp = client.delete(f"{API}/transactions/import/{batch_id}")
        assert resp.status_code == 200, resp.json()
        assert resp.json()["result"]["state"] == "deleted"
        assert client.get(f"{API}/transactions/import/{batch_id}").status_code == 404

    def test_undoing_a_committed_import_while_another_runs_is_409(self, ctx, client):
        map_everyday(ctx)
        batch_id, _ = stage_and_commit(client, [coffee()])
        with intake_ops.import_lock(ctx.db_path):
            resp = client.delete(f"{API}/transactions/import/{batch_id}")
        assert resp.status_code == 409
        assert resp.json()["busy"] is True
        assert len(stored(ctx)) == 1

    def test_committing_twice_is_409(self, ctx, client):
        map_everyday(ctx)
        batch_id, _ = stage_and_commit(client, [coffee()])
        resp = client.post(f"{API}/transactions/import/{batch_id}/commit", json={})
        assert resp.status_code == 409

    def test_the_same_file_again_stores_nothing(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [coffee(), coffee()])
        staged = upload(client, [coffee(), coffee()]).json()
        assert staged["preview"]["previously_imported_at"] is not None
        resp = client.post(
            f"{API}/transactions/import/{staged['batch_id']}/commit", json={},
        )
        assert resp.json()["result"]["inserted"] == 0
        assert len(stored(ctx)) == 2

    def test_commit_queues_the_classifier_when_it_is_on(self, ctx, framework):
        client = TestClient(_app(ctx, framework))
        map_everyday(ctx)
        _, body = stage_and_commit(client, [mystery()])
        assert body["batch"]["model_state"] == "pending"
        assert body["classifier_queued"] is True
        with framework_db.get_db(framework.db_path) as conn:
            keys = [r[0] for r in conn.execute(
                "SELECT key FROM shared_kv WHERE namespace = '_money_classify'"
            )]
        assert keys == [f"request:alice:{body['batch']['id']}"]

    def test_with_the_classifier_off_nothing_is_queued(self, ctx, framework):
        framework.money.classifier = False
        client = TestClient(_app(ctx, framework))
        map_everyday(ctx)
        _, body = stage_and_commit(client, [mystery()])
        assert body["batch"]["model_state"] == ""
        assert body["classifier_queued"] is False

    def test_mapping_a_waiting_account_queues_the_classifier_for_its_rows(
        self, ctx, framework,
    ):
        """ISSUE-1309: saving the import account classifies the waiting rows
        again, and a row the model never answered is queued for it."""
        from istota.money.core import intake
        from istota.money.core.transactions import normalize_monarch_for_store

        card = "160000000000000202"
        rows = [normalize_monarch_for_store({
            "id": "m-1", "date": "2026-12-02", "amount": -4.5, "pending": False,
            "merchant": {"name": "Mystery Vendor"}, "plaidName": "MYSTERY 0042",
            "category": {"name": "Nothing Known"},
            "account": {"id": card, "displayName": "Other Card"}, "notes": "", "tags": [],
        })]
        config = intake_ops.load_config(ctx)
        with get_db(ctx.db_path) as conn:
            ingested = intake.ingest_rows(conn, "monarch-api", rows, kind="sync", **config)
        assert ingested.unmapped == 1

        client = TestClient(_app(ctx, framework))
        resp = client.post(f"{API}/config/import-accounts", json={
            "source": "monarch-api", "source_account": card,
            "ledgers": {"household": "Liabilities:Example:Other"},
        })
        assert resp.status_code == 200, resp.text
        assert resp.json()["rebook"]["booked"] == 1
        with get_db(ctx.db_path) as conn:
            state = conn.execute(
                "SELECT model_state FROM money_transactions WHERE source_id = 'm-1'"
            ).fetchone()[0]
        assert state == "pending"
        with framework_db.get_db(framework.db_path) as conn:
            keys = [r[0] for r in conn.execute(
                "SELECT key FROM shared_kv WHERE namespace = '_money_classify'"
            )]
        assert keys == [f"request:alice:{ingested.batch_id}"]

    def test_retry_books_what_a_refusing_ledger_left(self, ctx, client):
        map_everyday(ctx)
        household = ctx.data_dir / "ledgers" / "household.beancount"
        good = household.read_text()
        # A balance assertion the entry breaks: bean-check refuses the append.
        household.write_text(
            good + f"2000-01-01 open {HOUSEHOLD_CONTRA}\n"
            f"2100-01-01 balance {HOUSEHOLD_CONTRA} 0.00 USD\n"
        )
        batch_id, body = stage_and_commit(client, [coffee()])
        assert list(body["result"]["booking"]["failed"]) == ["household"]
        assert "import-ref:" not in household.read_text()
        household.write_text(good)
        resp = client.post(f"{API}/transactions/import/{batch_id}/retry")
        assert resp.status_code == 200, resp.text
        assert resp.json()["booking"]["appended"] == 1
        assert "import-ref:" in household.read_text()


class TestUndo:
    def test_a_staged_batch_is_deleted(self, ctx, client):
        batch_id = upload(client, [coffee()]).json()["batch_id"]
        resp = client.delete(f"{API}/transactions/import/{batch_id}")
        assert resp.json()["result"]["state"] == "deleted"
        assert client.get(f"{API}/transactions/import/{batch_id}").status_code == 404

    def test_a_committed_batch_is_taken_out_keeping_the_users_rows(self, ctx, client):
        map_everyday(ctx)
        batch_id, _ = stage_and_commit(client, [coffee(), mystery()])
        kept_id = stored(ctx)[1]["id"]
        client.patch(f"{API}/transactions/imported/{kept_id}", json={"notes": "Mine"})
        resp = client.delete(f"{API}/transactions/import/{batch_id}")
        assert resp.status_code == 200, resp.text
        result = resp.json()["result"]
        assert result["state"] == "undone"
        assert result["deleted"] == 1
        assert result["kept"] == [{"id": kept_id, "reason": "user"}]
        assert ledger_text(ctx, "household").count("import-ref:") == 1


class TestWaitingImports:
    """A file previewed and not committed is listed, reopened and discarded."""

    def _waiting(self, client):
        return client.get(f"{API}/transactions/import").json()["waiting"]

    def test_lists_only_staged_ones_with_the_time_the_sweep_uses(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [coffee()])
        older = upload(client, [mystery()], name="First.csv").json()["batch_id"]
        newer = upload(client, [mystery()], name="Second.csv").json()["batch_id"]
        listed = self._waiting(client)
        assert [(b["id"], b["filename"], b["counts"]["rows"]) for b in listed] == [
            (newer, "Second.csv", 1), (older, "First.csv", 1),
        ]
        last, first = [datetime.fromisoformat(b["expires_at"]) for b in listed]
        with get_db(ctx.db_path) as conn:
            assert intake.sweep_stale_batches(conn, now=first) == 0
            assert intake.sweep_stale_batches(conn, now=last + timedelta(seconds=1)) == 2
        assert self._waiting(client) == []

    def test_a_discard_during_the_listing_does_not_break_it(self, ctx, client, monkeypatch):
        batch_id = upload(client, [coffee()]).json()["batch_id"]
        batch_status = intake.batch_status

        def discard_first(conn, listed_id):
            monkeypatch.setattr(intake, "batch_status", batch_status)
            intake_ops.discard(ctx, listed_id)
            return batch_status(conn, listed_id)

        monkeypatch.setattr(intake, "batch_status", discard_first)
        assert [b["id"] for b in self._waiting(client)] == [batch_id]
        assert self._waiting(client) == []

    def test_a_committed_batch_has_no_expiry(self, ctx, client):
        map_everyday(ctx)
        batch_id, _ = stage_and_commit(client, [coffee()])
        batch = client.get(f"{API}/transactions/import/{batch_id}").json()["batch"]
        assert batch["expires_at"] is None

    def test_discard_deletes_the_staged_batch_only(self, ctx, client):
        gone = upload(client, [coffee()]).json()["batch_id"]
        kept = upload(client, [mystery()]).json()["batch_id"]
        resp = client.post(f"{API}/transactions/import/{gone}/discard")
        assert resp.status_code == 200, resp.text
        assert resp.json()["result"]["state"] == "deleted"
        assert [b["id"] for b in self._waiting(client)] == [kept]
        with get_db(ctx.db_path) as conn:
            rows = conn.execute("SELECT DISTINCT batch_id FROM money_import_staged_rows")
            assert [r[0] for r in rows] == [kept]
        assert client.post(f"{API}/transactions/import/{gone}/discard").status_code == 404

    def test_discarding_after_a_commit_is_409_and_keeps_everything(self, ctx, client):
        map_everyday(ctx)
        batch_id, _ = stage_and_commit(client, [coffee()])
        before = (stored(ctx), ledger_text(ctx, "household"))
        resp = client.post(f"{API}/transactions/import/{batch_id}/discard")
        assert resp.status_code == 409
        assert (stored(ctx), ledger_text(ctx, "household")) == before
        batch = client.get(f"{API}/transactions/import/{batch_id}").json()["batch"]
        assert batch["state"] == "committed"

    def test_a_discard_racing_a_commit_waits_for_it_and_is_refused(
        self, ctx, client, monkeypatch,
    ):
        map_everyday(ctx)
        batch_id = upload(client, [coffee()]).json()["batch_id"]
        store_plan = intake._store_plan
        answers = []

        def discard():
            try:
                answers.append(intake_ops.discard(ctx, batch_id))
            except intake.BatchStateError as exc:
                answers.append(exc)

        racing = threading.Thread(target=discard)

        def store_while_discarding(*args, **kwargs):
            racing.start()
            racing.join(timeout=0.3)
            assert answers == []
            return store_plan(*args, **kwargs)

        monkeypatch.setattr(intake, "_store_plan", store_while_discarding)
        resp = client.post(f"{API}/transactions/import/{batch_id}/commit", json={})
        racing.join(timeout=30)
        assert resp.status_code == 200, resp.text
        assert isinstance(answers[0], intake.BatchStateError)
        assert len(stored(ctx)) == 1
        assert ledger_text(ctx, "household").count("import-ref:") == 1

    def test_another_users_batch_is_not_found(self, ctx, client, tmp_path, monkeypatch):
        batch_id = upload(client, [coffee()]).json()["batch_id"]
        (tmp_path / "bob").mkdir()
        bob = TestClient(_app(make_ctx(tmp_path / "bob", monkeypatch)))
        assert self._waiting(bob) == []
        assert bob.post(f"{API}/transactions/import/{batch_id}/discard").status_code == 404
        assert [b["id"] for b in self._waiting(client)] == [batch_id]


class TestRecentImports:
    def _sync_batch(self, ctx):
        with get_db(ctx.db_path) as conn:
            cur = conn.execute(
                "INSERT INTO money_import_batches(source, sha256, state, created_at,"
                " committed_at, kind) VALUES ('monarch-api', 'x', 'committed',"
                " '2026-12-10T09:00:00Z', '2026-12-10T09:00:00Z', 'sync')",
            )
            conn.commit()
            return cur.lastrowid

    def test_lists_committed_batches_with_their_kind_and_not_a_staged_one(self, ctx, client):
        map_everyday(ctx)
        file_batch, _ = stage_and_commit(client, [coffee()])
        sync_batch = self._sync_batch(ctx)
        upload(client, [mystery()], name="Later.csv")
        resp = client.get(f"{API}/transactions/import", params={"limit": 5})
        assert resp.status_code == 200, resp.text
        listed = resp.json()["batches"]
        assert [(b["id"], b["kind"]) for b in listed] == [
            (sync_batch, "sync"), (file_batch, "file"),
        ]
        assert listed[0]["source_label"] == "Monarch"

    def test_a_bad_limit_is_refused(self, ctx, client):
        resp = client.get(f"{API}/transactions/import", params={"limit": 0})
        assert resp.status_code == 400
        assert resp.json()["field"] == "limit"

    def test_a_sync_batch_cannot_be_undone(self, ctx, client):
        sync_batch = self._sync_batch(ctx)
        resp = client.delete(f"{API}/transactions/import/{sync_batch}")
        assert resp.status_code == 409


class TestReview:
    def test_list_and_summary(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [coffee(), mystery()])
        listed = client.get(f"{API}/transactions/imported").json()
        assert listed["total"] == 2
        row = listed["transactions"][0]
        assert row["description"] == "Unlisted Vendor"
        assert row["account_label"] == "Everyday card"
        assert row["review_flags"] == ["uncategorized"]
        assert [b["ledger"] for b in row["bookings"]] == ["household"]
        assert row["bookings"][0]["state"] == "booked"

        flagged = client.get(f"{API}/transactions/imported", params={"flag": "uncategorized"})
        assert [r["id"] for r in flagged.json()["transactions"]] == [row["id"]]
        summary = client.get(f"{API}/transactions/imported/summary").json()["counts"]
        assert summary["uncategorized"] == 1
        assert summary["total"] == 1
        assert summary["stored"] == 2

        one = client.get(f"{API}/transactions/imported/{row['id']}").json()
        assert one["transaction"]["id"] == row["id"]

    def test_the_ledger_filter_keeps_rows_booked_there(self, ctx, client):
        map_everyday(ctx)
        software_rule(ctx)
        stage_and_commit(client, [coffee(), software()])
        everywhere = client.get(f"{API}/transactions/imported").json()
        assert everywhere["total"] == 2

        studio = client.get(f"{API}/transactions/imported", params={"ledger": "Studio"}).json()
        assert studio["total"] == 1
        assert [r["description"] for r in studio["transactions"]] == ["Sample Software Co"]

        household = client.get(f"{API}/transactions/imported", params={"ledger": "household"})
        assert household.json()["total"] == 2

    def test_an_unknown_flag_is_400(self, client):
        resp = client.get(f"{API}/transactions/imported", params={"flag": "bogus"})
        assert resp.status_code == 400
        assert resp.json()["field"] == "flag"

    def test_reclassify_rewrites_the_entry(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        category = config_store.create_category(
            ctx.db_path, name="Supplies", group_name="Studio", kind="expense",
            account="Expenses:Studio:Supplies",
        )
        resp = client.patch(
            f"{API}/transactions/imported/{txn_id}",
            json={"category_id": category["id"], "payee": "Unlisted", "tags": ["business"]},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["transaction"]["class_method"] == "user"
        assert body["transaction"]["review_flags"] == []
        assert body["booking"]["replaced"] == 1
        assert body["booking"]["appended"] == 1
        assert "Expenses:Studio:Supplies" in ledger_text(ctx, "household")
        assert BUSINESS_CONTRA in ledger_text(ctx, "studio")

    def test_a_bad_reclassify_is_400_with_its_field(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        resp = client.patch(f"{API}/transactions/imported/{txn_id}", json={"tags": ["nope"]})
        assert resp.status_code == 400
        assert resp.json()["field"] == "tags"

    def test_preview_shows_each_ledgers_entry_and_writes_nothing(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        before = (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx))
        resp = client.post(
            f"{API}/transactions/imported/{txn_id}/preview",
            json={"tags": ["business"], "payee": "Unlisted"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        by_ledger = {entry["ledger"]: entry for entry in body["ledgers"]}
        assert by_ledger["household"]["action"] == "replace"
        assert by_ledger["studio"]["action"] == "append"
        assert by_ledger["studio"]["contra_account"] == BUSINESS_CONTRA
        assert '"Unlisted"' in by_ledger["studio"]["entry"]
        assert body["classification"]["tags"] == ["business"]
        assert (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx)) == before

    def test_an_unknown_row_is_404(self, client):
        assert client.patch(f"{API}/transactions/imported/999", json={}).status_code == 404

    def test_accept_releases_held_bookings_in_bulk(self, ctx, client):
        from istota.money.core import intake

        map_everyday(ctx)
        stage_and_commit(client, [mystery(), mystery("Dec-05-2026")])
        ids = [row["id"] for row in stored(ctx)]
        # As the classifier leaves a row: its tag, no rule's.
        with get_db(ctx.db_path) as conn:
            conn.execute(
                "UPDATE money_transactions SET tags_json = '[\"business\"]',"
                " class_method = 'model'"
            )
            conn.commit()
            intake.sync_rows(conn, ids, **intake_ops._booking_config(intake_ops.load_config(ctx)))
        assert all(bookings(ctx, i)["studio"]["state"] == "held" for i in ids)
        resp = client.post(f"{API}/transactions/imported/{ids[0]}/accept", json={"ids": ids})
        assert resp.status_code == 200, resp.text
        assert resp.json()["booking"]["appended"] == 2
        assert all(bookings(ctx, i)["studio"]["state"] == "booked" for i in ids)
        assert [row["confirmed_at"] is not None for row in stored(ctx)] == [True, True]

    def test_bad_accept_ids_are_400(self, client):
        resp = client.post(f"{API}/transactions/imported/1/accept", json={"ids": ["x"]})
        assert resp.status_code == 400


class TestSplits:
    """A split through PATCH and preview: the business half into the tagged ledger."""

    BUSINESS_HALF = [{"percent": "50", "tags": ["business"]}, {"rest": True}]

    @pytest.fixture
    def txn_id(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        return stored(ctx)[0]["id"]

    def test_patch_books_the_share_and_answers_the_split(self, ctx, client, txn_id):
        resp = client.patch(
            f"{API}/transactions/imported/{txn_id}", json={"splits": self.BUSINESS_HALF},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["transaction"]["splits"] == self.BUSINESS_HALF
        assert body["booking"]["appended"] == 1
        by_ledger = {b["ledger"]: b for b in body["transaction"]["bookings"]}
        assert by_ledger["studio"]["amount"] == "3.50"
        assert by_ledger["household"]["amount"] == "7.00"
        assert 'full-amount: "7.00 USD"' in ledger_text(ctx, "studio")
        assert BUSINESS_CONTRA in ledger_text(ctx, "studio")

        cleared = client.patch(f"{API}/transactions/imported/{txn_id}", json={"splits": []})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["transaction"]["splits"] == []
        assert cleared.json()["booking"]["removed"] == 1

    def test_preview_shows_each_ledgers_share_and_writes_nothing(self, ctx, client, txn_id):
        before = (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx))
        resp = client.post(
            f"{API}/transactions/imported/{txn_id}/preview", json={"splits": self.BUSINESS_HALF},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["classification"]["splits"] == self.BUSINESS_HALF
        by_ledger = {entry["ledger"]: entry for entry in body["ledgers"]}
        assert by_ledger["studio"]["action"] == "append"
        assert "3.50 USD" in by_ledger["studio"]["entry"]
        assert "#business" in by_ledger["studio"]["entry"]
        assert (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx)) == before

    def test_fixed_amounts_over_the_amount_are_400_on_the_first_fixed_part(
        self, ctx, client, txn_id,
    ):
        before = (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx))
        too_much = [{"amount": "9.00", "tags": ["business"]}, {"rest": True}]
        for resp in (
            client.patch(f"{API}/transactions/imported/{txn_id}", json={"splits": too_much}),
            client.post(
                f"{API}/transactions/imported/{txn_id}/preview", json={"splits": too_much},
            ),
        ):
            assert resp.status_code == 400
            body = resp.json()
            assert body["field"] == "splits[0].amount"
            assert body["error"] == "the fixed amounts add up to more than the transaction"
        assert (ledger_text(ctx, "household"), ledger_text(ctx, "studio"), stored(ctx)) == before

    def test_a_bad_part_is_400_with_its_path(self, client, txn_id):
        resp = client.patch(
            f"{API}/transactions/imported/{txn_id}",
            json={"splits": [{"percent": "120", "tags": ["business"]}, {"rest": True}]},
        )
        assert resp.status_code == 400
        assert resp.json()["field"] == "splits[0].percent"
        unknown_tag = client.patch(
            f"{API}/transactions/imported/{txn_id}",
            json={"splits": [{"percent": "50", "tags": ["nope"]}, {"rest": True}]},
        )
        assert unknown_tag.status_code == 400
        assert unknown_tag.json()["field"] == "splits[0].tags[0]"


class TestLedgerRelease:
    """Book into and Leave out: the per-ledger decisions on a held row."""

    @pytest.fixture
    def held(self, ctx, client):
        from istota.money.core import intake

        map_everyday(ctx)
        stage_and_commit(client, [mystery(), mystery("Dec-05-2026"), mystery("Dec-06-2026")])
        ids = [row["id"] for row in stored(ctx)]
        # As the classifier leaves a row: its tag, no rule's.
        with get_db(ctx.db_path) as conn:
            conn.execute(
                "UPDATE money_transactions SET tags_json = '[\"business\"]',"
                " class_method = 'model'"
            )
            conn.commit()
            intake.sync_rows(conn, ids, **intake_ops._booking_config(intake_ops.load_config(ctx)))
        assert all(bookings(ctx, i)["studio"]["state"] == "held" for i in ids)
        assert all(bookings(ctx, i)["studio"]["reason"] == "model_tag" for i in ids)
        return ids

    def test_book_into_one_row_then_several(self, ctx, client, held):
        resp = client.post(
            f"{API}/transactions/imported/{held[0]}/book-into", json={"ledger": "studio"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["booking"]["appended"] == 1
        (row,) = body["transactions"]
        assert row["book_into"] == ["studio"]
        studio = next(b for b in row["bookings"] if b["ledger"] == "studio")
        assert (studio["state"], studio["reason"]) == ("booked", "")
        resp = client.post(
            f"{API}/transactions/imported/{held[1]}/book-into",
            json={"ledger": "Studio", "ids": held[1:]},
        )
        assert resp.status_code == 200, resp.text
        assert [r["id"] for r in resp.json()["transactions"]] == held[1:]
        assert all(bookings(ctx, i)["studio"]["state"] == "booked" for i in held)
        assert "Equity:Owner-Contributions" in ledger_text(ctx, "studio")

    def test_leave_out_several_rows(self, ctx, client, held):
        resp = client.post(
            f"{API}/transactions/imported/{held[0]}/leave-out",
            json={"ledger": "studio", "ids": held},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["booking"]["removed"] == 3
        for row in stored(ctx):
            assert json.loads(row["skip_ledgers_json"]) == ["studio"]
            assert row["class_method"] == "user"
        assert all(bookings(ctx, i)["studio"]["state"] == "removed" for i in held)

    def test_a_ledger_the_row_does_not_route_into_is_409_and_nothing_moves(
        self, ctx, client, held,
    ):
        resp = client.post(
            f"{API}/transactions/imported/{held[0]}/book-into",
            json={"ledger": "elsewhere", "ids": held},
        )
        assert resp.status_code == 409
        assert all(bookings(ctx, i)["studio"]["state"] == "held" for i in held)
        assert all(json.loads(r["book_into_json"]) == [] for r in stored(ctx))

    @pytest.mark.parametrize("path", ["book-into", "leave-out"])
    @pytest.mark.parametrize("body, field", [
        ({}, "ledger"),
        ({"ledger": ""}, "ledger"),
        ({"ledger": "studio", "ids": ["x"]}, "ids"),
        ({"ledger": "studio", "extra": 1}, "extra"),
    ])
    def test_a_bad_body_is_400_with_its_field(self, client, held, path, body, field):
        resp = client.post(f"{API}/transactions/imported/{held[0]}/{path}", json=body)
        assert resp.status_code == 400, resp.text
        assert resp.json()["field"] == field

    def test_an_unknown_row_is_404(self, client, held):
        resp = client.post(
            f"{API}/transactions/imported/{held[0]}/book-into",
            json={"ledger": "studio", "ids": [999]},
        )
        assert resp.status_code == 404


class TestDuplicates:
    @pytest.fixture
    def duplicate(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [coffee()])
        # The same charge, its description changed by the source.
        renamed = Row("Riverside Coffee Co", "Dec-03-2026", "Food",
                      "Restaurants, convenience & coffee", "EXPENSE", EVERYDAY, "-4.50")
        stage_and_commit(client, [renamed])
        row = stored(ctx)[1]
        assert json.loads(row["review_flags_json"]) == ["possible_duplicate"]
        return row["id"]

    def test_the_review_row_names_what_it_may_duplicate(self, ctx, client, duplicate):
        row = client.get(f"{API}/transactions/imported/{duplicate}").json()["transaction"]
        assert row["duplicate_of"]["kind"] == "import"
        assert row["duplicate_of"]["description"] == "Riverside Coffee"
        assert row["bookings"] == []

    def test_book_it(self, ctx, client, duplicate):
        resp = client.post(
            f"{API}/transactions/imported/{duplicate}/duplicate", json={"decision": "book"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["transaction"]["review_flags"] == []
        assert bookings(ctx, duplicate)["household"]["state"] == "booked"

    def test_discard_keeps_the_row_skipped(self, ctx, client, duplicate):
        resp = client.post(
            f"{API}/transactions/imported/{duplicate}/duplicate", json={"decision": "discard"},
        )
        assert resp.status_code == 200, resp.text
        row = resp.json()["transaction"]
        assert (row["skip"], row["class_method"], row["review_flags"]) == (True, "user", [])
        assert bookings(ctx, duplicate) == {}
        assert ledger_text(ctx, "household").count("import-ref:") == 1

    def test_a_row_that_is_not_a_duplicate_is_409(self, ctx, client, duplicate):
        first = stored(ctx)[0]["id"]
        resp = client.post(
            f"{API}/transactions/imported/{first}/duplicate", json={"decision": "book"},
        )
        assert resp.status_code == 409

    def test_a_bad_decision_is_400(self, client, duplicate):
        resp = client.post(
            f"{API}/transactions/imported/{duplicate}/duplicate", json={"decision": "maybe"},
        )
        assert resp.status_code == 400
        assert resp.json()["field"] == "decision"


def _stamp_edited(ctx, ledger, entry_id):
    path = ctx.data_dir / "ledgers" / f"{ledger}.beancount"
    text = path.read_text()
    marker = f'  id: "{entry_id}"\n'
    assert marker in text
    path.write_text(text.replace(marker, marker + '  edited: "2026-12-12"\n'))


class TestReset:
    def test_reset_rewrites_an_entry_edited_by_hand(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        _stamp_edited(ctx, "household", bookings(ctx, txn_id)["household"]["entry_id"])
        client.patch(f"{API}/transactions/imported/{txn_id}", json={"payee": "Renamed"})
        assert bookings(ctx, txn_id)["household"]["state"] == "diverged"

        resp = client.post(f"{API}/transactions/imported/{txn_id}/reset", json={"to": "ledger"})
        assert resp.status_code == 200, resp.text
        assert bookings(ctx, txn_id)["household"]["state"] == "booked"
        text = ledger_text(ctx, "household")
        assert '"Renamed"' in text
        assert "edited:" not in text
        assert resp.json()["transaction"]["review_flags"] == []

    def test_reset_books_again_an_entry_deleted_by_hand(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        household = ctx.data_dir / "ledgers" / "household.beancount"
        household.write_text(LEDGER_TEXT.format(name="household"))
        client.patch(f"{API}/transactions/imported/{txn_id}", json={"payee": "Renamed"})
        assert bookings(ctx, txn_id)["household"]["state"] == "diverged"

        resp = client.post(f"{API}/transactions/imported/{txn_id}/reset", json={"to": "ledger"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["booking"]["appended"] == 1
        assert bookings(ctx, txn_id)["household"]["state"] == "booked"
        assert household.read_text().count("import-ref:") == 1

    def test_reset_to_rules_drops_the_users_classification(self, ctx, client):
        map_everyday(ctx)
        software_rule(ctx)
        stage_and_commit(client, [software()])
        txn_id = stored(ctx)[0]["id"]
        client.patch(f"{API}/transactions/imported/{txn_id}", json={
            "payee": "Mine", "tags": [],
        })
        assert "studio" not in {
            ledger for ledger, b in bookings(ctx, txn_id).items() if b["state"] == "booked"
        }
        resp = client.post(f"{API}/transactions/imported/{txn_id}/reset", json={"to": "rules"})
        assert resp.status_code == 200, resp.text
        row = resp.json()["transaction"]
        assert (row["class_method"], row["payee"], row["tags"]) == (
            "rule", "Sample Software", ["business"],
        )
        assert row["confirmed_at"] is None
        assert bookings(ctx, txn_id)["studio"]["state"] == "booked"

    def test_a_bad_target_is_400(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        resp = client.post(f"{API}/transactions/imported/{txn_id}/reset", json={"to": "x"})
        assert resp.status_code == 400
        assert resp.json()["field"] == "to"


REBOOKED = "Expenses:Subscriptions-and-Apps"


def _rebook_by_hand(ctx, ledger, booking, account=REBOOKED):
    """Move the entry's posting to `account` and stamp it `edited:`, as a
    person rebooking it in the ledger would (ISSUE-1290)."""
    path = ctx.data_dir / "ledgers" / f"{ledger}.beancount"
    text = path.read_text()
    assert booking["posting_account"] in text
    text = text.replace(booking["posting_account"], account)
    path.write_text(f"2020-01-01 open {account}\n" + text)
    _stamp_edited(ctx, ledger, booking["entry_id"])


class TestDivergedEntries:
    """What a diverged entry holds now, beside what the store booked, and
    what Reset would write in its place (ISSUE-1290)."""

    @pytest.fixture
    def rebooked(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        booking = bookings(ctx, txn_id)["household"]
        _rebook_by_hand(ctx, "household", booking)
        client.patch(f"{API}/transactions/imported/{txn_id}", json={"payee": "Renamed"})
        assert bookings(ctx, txn_id)["household"]["state"] == "diverged"
        return txn_id, booking

    def test_the_review_row_shows_the_entry_as_the_ledger_holds_it(self, ctx, client, rebooked):
        txn_id, booking = rebooked
        row = client.get(f"{API}/transactions/imported/{txn_id}").json()["transaction"]
        (household,) = [b for b in row["bookings"] if b["ledger"] == "household"]
        assert household["posting_account"] == booking["posting_account"]
        assert household["in_ledger"] == {
            "status": "present", "accounts": [REBOOKED, HOUSEHOLD_CONTRA],
            "payee": "Unlisted Vendor", "narration": "Uncharted", "tags": [],
            "differs": [{"field": "payee", "stored": "Renamed", "ledger": "Unlisted Vendor"}],
        }
        listed = client.get(f"{API}/transactions/imported", params={"flag": "diverged"}).json()
        (listed_row,) = listed["transactions"]
        assert listed_row["bookings"] == row["bookings"]

    def test_a_booked_entry_is_not_read_from_the_ledger(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        row = client.get(f"{API}/transactions/imported/{txn_id}").json()["transaction"]
        assert [b["in_ledger"] for b in row["bookings"]] == [None]

    def test_reset_preview_names_what_reset_would_write_and_writes_nothing(
        self, ctx, client, rebooked,
    ):
        txn_id, booking = rebooked
        before = ledger_text(ctx, "household")
        resp = client.get(f"{API}/transactions/imported/{txn_id}/reset-preview")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["blocked"] is None
        (household,) = body["ledgers"]
        assert household["ledger"] == "household"
        assert household["action"] == "replace"
        assert household["stored"] == {
            "posting_account": booking["posting_account"],
            "contra_account": HOUSEHOLD_CONTRA,
        }
        assert household["in_ledger"]["accounts"] == [REBOOKED, HOUSEHOLD_CONTRA]
        # The fallback the issue was about: Reset books from the row, not the edit.
        assert household["posting_account"] == booking["posting_account"]
        assert household["contra_account"] == HOUSEHOLD_CONTRA
        assert booking["entry_id"] in household["entry"]
        assert ledger_text(ctx, "household") == before

        reset = client.post(f"{API}/transactions/imported/{txn_id}/reset", json={"to": "ledger"})
        assert "diverged" not in reset.json()["transaction"]["review_flags"]
        assert bookings(ctx, txn_id)["household"]["state"] == "booked"
        # Only the hand-added `open` still names it; the entry no longer does.
        assert ledger_text(ctx, "household").count(REBOOKED) == 1

    def test_reset_preview_removes_where_the_row_no_longer_routes(self, ctx, client):
        map_everyday(ctx)
        software_rule(ctx)
        stage_and_commit(client, [software()])
        txn_id = stored(ctx)[0]["id"]
        studio = bookings(ctx, txn_id)["studio"]
        _rebook_by_hand(ctx, "studio", studio)
        client.patch(f"{API}/transactions/imported/{txn_id}", json={"tags": []})
        assert bookings(ctx, txn_id)["studio"]["state"] == "diverged"

        (entry,) = client.get(
            f"{API}/transactions/imported/{txn_id}/reset-preview",
        ).json()["ledgers"]
        assert (entry["ledger"], entry["action"], entry["entry"]) == ("studio", "remove", None)
        assert entry["in_ledger"]["status"] == "present"

    def test_reset_preview_books_again_an_entry_deleted_by_hand(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        household = ctx.data_dir / "ledgers" / "household.beancount"
        household.write_text(LEDGER_TEXT.format(name="household"))
        client.patch(f"{API}/transactions/imported/{txn_id}", json={"payee": "Renamed"})

        (entry,) = client.get(
            f"{API}/transactions/imported/{txn_id}/reset-preview",
        ).json()["ledgers"]
        assert entry["action"] == "book"
        assert entry["in_ledger"] == {"status": "missing", "accounts": []}
        assert entry["posting_account"] == bookings(ctx, txn_id)["household"]["posting_account"]
        # The sync picks the new id, so no text is shown with one that never lands.
        assert entry["entry"] is None

    def test_reset_leaves_a_row_on_an_unmapped_account_alone(self, ctx, client, rebooked):
        txn_id, _ = rebooked
        with get_db(ctx.db_path) as conn:
            conn.execute(
                "UPDATE money_transactions SET review_flags_json = ? WHERE id = ?",
                (json.dumps(["diverged", "unmapped_account"]), txn_id),
            )
            conn.commit()
        before = ledger_text(ctx, "household")
        body = client.get(f"{API}/transactions/imported/{txn_id}/reset-preview").json()
        assert body["blocked"] == "unmapped_account"
        assert [(e["action"], e["reason"]) for e in body["ledgers"]] == [("none", "blocked")]

        resp = client.post(f"{API}/transactions/imported/{txn_id}/reset", json={"to": "ledger"})
        assert resp.status_code == 200, resp.text
        assert bookings(ctx, txn_id)["household"]["state"] == "diverged"
        assert ledger_text(ctx, "household") == before

    def test_several_rows_read_each_ledger_once(self, ctx, client, monkeypatch):
        from istota.money.core import edit, intake

        map_everyday(ctx)
        stage_and_commit(client, [mystery(), mystery(date="Dec-05-2026")])
        ids = [r["id"] for r in stored(ctx)]
        for txn_id in ids:
            _stamp_edited(ctx, "household", bookings(ctx, txn_id)["household"]["entry_id"])
            client.patch(f"{API}/transactions/imported/{txn_id}", json={"payee": "Renamed"})
        reads = []
        real = edit.read_entries
        monkeypatch.setattr(
            intake.ledger_edit, "read_entries",
            lambda path, wanted: reads.append(path) or real(path, wanted),
        )
        config = intake_ops._booking_config(intake_ops.load_config(ctx, rules=False))
        with get_db(ctx.db_path) as conn:
            rows = intake.get_imported_rows(conn, ids, **config)
        assert [r["id"] for r in rows] == ids
        assert all(r["bookings"][0]["in_ledger"]["status"] == "present" for r in rows)
        assert len(reads) == 1

    def test_reset_preview_of_a_row_with_nothing_diverged_is_empty(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        body = client.get(f"{API}/transactions/imported/{txn_id}/reset-preview").json()
        assert body["ledgers"] == []

    def test_reset_preview_of_an_unknown_row_is_404(self, client):
        assert client.get(f"{API}/transactions/imported/999/reset-preview").status_code == 404


class TestClassifyAgain:
    def test_off_is_409(self, ctx, client):
        assert client.post(f"{API}/transactions/imported/classify-again").status_code == 409

    def test_failed_rows_go_back_to_pending_and_are_queued(self, ctx, framework):
        client = TestClient(_app(ctx, framework))
        map_everyday(ctx)
        _, body = stage_and_commit(client, [mystery()])
        batch_id = body["batch"]["id"]
        with get_db(ctx.db_path) as conn:
            conn.execute("UPDATE money_transactions SET model_state = 'failed'")
            conn.execute("UPDATE money_import_batches SET model_state = 'failed'")
            conn.commit()
        with framework_db.get_db(framework.db_path) as conn:
            conn.execute("DELETE FROM shared_kv WHERE namespace = '_money_classify'")
        resp = client.post(f"{API}/transactions/imported/classify-again")
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"status": "ok", "requeued": 1, "batches": [batch_id], "queued": 1}
        assert stored(ctx)[0]["model_state"] == "pending"
        assert client.get(f"{API}/transactions/import/{batch_id}").json()[
            "batch"]["model_state"] == "pending"

    def test_uncategorized_rows_go_too_unless_someone_settled_them(self, ctx, framework):
        """An uncategorized row the classifier answered, or never saw, can use a second pass."""
        client = TestClient(_app(ctx, framework))
        map_everyday(ctx)
        stage_and_commit(client, [
            mystery("Dec-04-2026"), mystery("Dec-05-2026"),
            mystery("Dec-06-2026"), mystery("Dec-07-2026"),
        ])
        ids = [row["id"] for row in stored(ctx)]
        with get_db(ctx.db_path) as conn:
            conn.execute("UPDATE money_transactions SET model_state = 'done'")
            conn.execute("UPDATE money_transactions SET model_state = '' WHERE id = ?", (ids[1],))
            conn.execute(
                "UPDATE money_transactions SET class_method = 'user' WHERE id = ?", (ids[2],),
            )
            conn.execute(
                "UPDATE money_transactions SET confirmed_at = '2026-12-13T00:00:00Z'"
                " WHERE id = ?", (ids[3],),
            )
            conn.execute("UPDATE money_import_batches SET model_state = 'done'")
            conn.commit()
        with framework_db.get_db(framework.db_path) as conn:
            conn.execute("DELETE FROM shared_kv WHERE namespace = '_money_classify'")

        resp = client.post(f"{API}/transactions/imported/classify-again")

        assert resp.status_code == 200, resp.text
        assert resp.json()["requeued"] == 2
        states = {row["id"]: row["model_state"] for row in stored(ctx)}
        assert [states[i] for i in ids] == ["pending", "pending", "done", "done"]


class TestApplyRule:
    def test_dry_run_then_apply(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [software()])
        rule = software_rule(ctx)
        url = f"{API}/config/transaction-rules/{rule['id']}/apply"
        dry = client.post(url, json={"dry_run": True})
        assert dry.status_code == 200, dry.text
        assert (dry.json()["in_scope"], dry.json()["changed"]) == (1, 1)
        assert dry.json()["changes"][0]["after"]["payee"] == "Sample Software"
        assert stored(ctx)[0]["payee"] is None

        real = client.post(url, json={"dry_run": False, "token": dry.json()["token"]})
        assert real.status_code == 200, real.text
        assert real.json()["booking"]["appended"] == 1
        assert stored(ctx)[0]["payee"] == "Sample Software"
        assert "Sample Software" in ledger_text(ctx, "studio")

    def test_applying_without_the_token_is_400(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [software()])
        rule = software_rule(ctx)
        resp = client.post(
            f"{API}/config/transaction-rules/{rule['id']}/apply", json={"dry_run": False},
        )
        assert resp.status_code == 400
        assert resp.json()["field"] == "token"
        assert stored(ctx)[0]["payee"] is None

    def test_a_stale_token_is_409(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [software()])
        rule = software_rule(ctx)
        resp = client.post(
            f"{API}/config/transaction-rules/{rule['id']}/apply",
            json={"dry_run": False, "token": "0" * 32},
        )
        assert resp.status_code == 409
        assert resp.json()["stale"] is True
        assert stored(ctx)[0]["payee"] is None

    def test_the_dry_run_takes_a_page(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [software(), software(date="Dec-05-2026")])
        rule = software_rule(ctx)
        resp = client.post(
            f"{API}/config/transaction-rules/{rule['id']}/apply",
            json={"dry_run": True, "limit": 1, "offset": 1},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert (body["changed"], len(body["changes"]), body["offset"]) == (2, 1, 1)

    def test_an_unknown_rule_is_404(self, client):
        resp = client.post(f"{API}/config/transaction-rules/9999/apply", json={"dry_run": True})
        assert resp.status_code == 404


class TestLedgerViews:
    def test_transactions_carry_their_imported_id(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        with open(ctx.data_dir / "ledgers" / "household.beancount", "a") as fh:
            fh.write(
                '\n2026-12-01 * "By hand" "Typed"\n  id: "hand-1"\n'
                f"  Expenses:Misc   1.00 USD\n  {HOUSEHOLD_CONTRA}\n"
            )
            fh.write("2000-01-01 open Expenses:Misc\n")
        resp = client.get(f"{API}/transactions", params={"ledger": "household"})
        assert resp.status_code == 200, resp.text
        by_id = {row["id"]: row["imported_id"] for row in resp.json()["transactions"]}
        assert by_id["hand-1"] is None
        assert txn_id in by_id.values()

    def test_the_rule_preview_reads_imported_rows(self, ctx, client):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        resp = client.post(f"{API}/config/transaction-rules/preview", json={
            "source": SOURCE,
            "conditions": [{"field": "description", "op": "contains", "value": "UNLISTED"}],
        })
        assert resp.status_code == 200, resp.text
        assert resp.json()["matched"] == 1
        assert resp.json()["examples"][0]["payee"] == "Unlisted Vendor"


class TestTagRename:
    def _rename(self, ctx, client, new_name):
        tag = config_store.get_tag_by_name(ctx.db_path, "business")
        return client.put(f"{API}/config/tags/{tag['id']}", json={"name": new_name})

    def test_a_rename_follows_the_tag_into_rules_routes_rows_and_ledgers(self, ctx, client):
        map_everyday(ctx)
        rule = software_rule(ctx)
        stage_and_commit(client, [coffee(), software()])
        row = next(r for r in stored(ctx) if r["description"] == "Sample Software Co")
        assert "#business" in ledger_text(ctx, "studio")

        resp = self._rename(ctx, client, "Studio-Work")
        assert resp.status_code == 200, resp.text
        assert resp.json()["tag"]["name"] == "studio-work"
        assert resp.json()["tag"]["rule_count"] == 1

        actions = config_store.get_transaction_rule(ctx.db_path, rule["id"])["actions"]
        assert {"type": "tags", "add": ["studio-work"]} in actions
        studio_route = next(
            r for r in config_store.list_ledger_routes(ctx.db_path) if r["ledger"] == "studio"
        )
        assert studio_route["tag"] == "studio-work"

        after = next(r for r in stored(ctx) if r["id"] == row["id"])
        assert json.loads(after["tags_json"]) == ["studio-work"]
        assert json.loads(after["rule_tags_json"]) == ["studio-work"]

        assert bookings(ctx, row["id"])["studio"]["state"] == "booked"
        studio = ledger_text(ctx, "studio")
        assert "#studio-work" in studio
        assert "#business" not in studio
        assert config_store.get_tag_by_name(ctx.db_path, "business") is None
        # Both entries carry the tag: household's and studio's.
        assert resp.json()["entries"] == {"rebooked": 2, "in_place": 0, "left": []}

    def test_a_rename_follows_the_tag_into_a_split_part_and_rebooks_its_row(
        self, ctx, client,
    ):
        map_everyday(ctx)
        stage_and_commit(client, [mystery()])
        txn_id = stored(ctx)[0]["id"]
        resp = client.patch(f"{API}/transactions/imported/{txn_id}", json={
            "splits": [{"percent": "50", "tags": ["business"]}, {"rest": True}],
        })
        assert resp.status_code == 200, resp.text
        assert "#business" in ledger_text(ctx, "studio")

        resp = self._rename(ctx, client, "studio-work")

        assert resp.status_code == 200, resp.text
        after = next(r for r in stored(ctx) if r["id"] == txn_id)
        assert json.loads(after["splits_json"]) == [
            {"percent": "50", "tags": ["studio-work"]}, {"rest": True},
        ]
        assert json.loads(after["tags_json"]) == []
        assert bookings(ctx, txn_id)["studio"]["state"] == "booked"
        studio = ledger_text(ctx, "studio")
        assert "#studio-work" in studio
        assert "#business" not in studio
        # The booking pass rewrote the studio entry; the household entry
        # carries no part's tag and is unchanged.
        assert resp.json()["entries"] == {"rebooked": 1, "in_place": 0, "left": []}

    def _booked_software(self, ctx, client):
        map_everyday(ctx)
        software_rule(ctx)
        stage_and_commit(client, [software()])
        txn_id = stored(ctx)[0]["id"]
        return txn_id, bookings(ctx, txn_id)["studio"]

    def _assert_renamed_by_hand(self, ctx, resp, rebooked=1):
        assert resp.status_code == 200, resp.text
        studio = ledger_text(ctx, "studio")
        assert "#studio-work" in studio
        assert "#business" not in studio
        # The hand edit stays: the stamp and everything else.
        assert 'edited: "2026-12-12"' in studio
        # Household's entry is booked, so the pass rewrites it; studio's is the hand edit.
        assert resp.json()["entries"] == {"rebooked": rebooked, "in_place": 1, "left": []}

    def test_a_rename_reaches_an_entry_edited_by_hand(self, ctx, client):
        """ISSUE-1294: an `edited:` entry kept `#old` while its row said `new`."""
        txn_id, studio = self._booked_software(ctx, client)
        path = ctx.data_dir / "ledgers" / "studio.beancount"
        posting = f"  {studio['posting_account']}  21.00 USD\n"
        assert posting in path.read_text()
        path.write_text(
            "2020-01-01 open Expenses:Studio-Tools\n"
            + path.read_text().replace(posting, "  Expenses:Studio-Tools  21.00 USD\n")
        )
        _stamp_edited(ctx, "studio", studio["entry_id"])

        resp = self._rename(ctx, client, "studio-work")

        self._assert_renamed_by_hand(ctx, resp)
        assert "  Expenses:Studio-Tools  21.00 USD" in ledger_text(ctx, "studio")
        assert bookings(ctx, txn_id)["studio"]["state"] == "diverged"

    def test_a_rename_reaches_an_accepted_edit(self, ctx, client):
        txn_id, studio = self._booked_software(ctx, client)
        _stamp_edited(ctx, "studio", studio["entry_id"])
        client.patch(f"{API}/transactions/imported/{txn_id}", json={"payee": "Renamed"})
        accepted = client.post(f"{API}/transactions/imported/{txn_id}/accept", json={})
        assert accepted.status_code == 200, accepted.text
        assert bookings(ctx, txn_id)["studio"]["reason"] == "accepted"

        resp = self._rename(ctx, client, "studio-work")

        self._assert_renamed_by_hand(ctx, resp)
        assert '"Sample Software"' in ledger_text(ctx, "studio")
        assert bookings(ctx, txn_id)["studio"]["reason"] == "accepted"

    def test_a_rename_reaches_a_legacy_entry(self, ctx, client):
        """The legacy sync's entry has no booking the store rewrites, nor `id:`."""
        software_rule(ctx)
        path = ctx.data_dir / "ledgers" / "studio.beancount"
        path.write_text(path.read_text() + (
            "2000-01-01 open Expenses:Software\n"
            f"2000-01-01 open {BUSINESS_CONTRA}\n"
            '2026-11-02 * "Sample Software" "Software" #business\n'
            '  monarch-id: "m-1"\n'
            '  edited: "2026-12-12"\n'
            "  Expenses:Software  21.00 USD\n"
            f"  {BUSINESS_CONTRA}\n"
        ))

        resp = self._rename(ctx, client, "studio-work")

        self._assert_renamed_by_hand(ctx, resp, rebooked=0)

    def test_a_ledger_that_refuses_names_the_entries_left_behind(self, ctx, client):
        txn_id, studio = self._booked_software(ctx, client)
        _stamp_edited(ctx, "studio", studio["entry_id"])
        path = ctx.data_dir / "ledgers" / "studio.beancount"
        path.write_text(path.read_text() + (
            '\n2026-11-03 * "Typed" "Unopened"\n  Expenses:Nowhere  1.00 USD\n'
            f"  {BUSINESS_CONTRA}\n"
        ))
        before = path.read_text()

        resp = self._rename(ctx, client, "studio-work")

        assert resp.status_code == 200, resp.text
        assert path.read_text() == before
        entries = resp.json()["entries"]
        assert entries["in_place"] == 0
        assert entries["left"] == [
            {"ledger": "studio", "entry": studio["entry_id"], "reason": "invalid"},
        ]

    def test_a_diverged_entry_shows_tags_the_store_did_not_book(self, ctx, client):
        txn_id, studio = self._booked_software(ctx, client)
        path = ctx.data_dir / "ledgers" / "studio.beancount"
        path.write_text(path.read_text().replace("#business", "#business #side"))
        _stamp_edited(ctx, "studio", studio["entry_id"])
        # A pass meeting the stamp, as the next sync would; nothing else changes.
        with get_db(ctx.db_path) as conn:
            intake_ops.intake.sync_rows(
                conn, [txn_id],
                **intake_ops._booking_config(intake_ops.load_config(ctx, rules=False)),
            )
        assert bookings(ctx, txn_id)["studio"]["state"] == "diverged"

        row = client.get(f"{API}/transactions/imported/{txn_id}").json()["transaction"]
        (view,) = [b["in_ledger"] for b in row["bookings"] if b["ledger"] == "studio"]
        assert view["tags"] == ["business", "side"]
        assert view["differs"] == [
            {"field": "tags", "stored": ["business"], "ledger": ["business", "side"]},
        ]

    def test_a_rename_refuses_while_an_import_holds_the_lock(self, ctx, client):
        software_rule(ctx)
        with intake_ops.import_lock(ctx.db_path):
            resp = self._rename(ctx, client, "studio-work")
        assert resp.status_code == 409, resp.text
        assert config_store.get_tag_by_name(ctx.db_path, "business") is not None

    def test_a_change_that_keeps_the_name_takes_no_lock(self, ctx, client):
        software_rule(ctx)
        tag = config_store.get_tag_by_name(ctx.db_path, "business")
        with intake_ops.import_lock(ctx.db_path):
            resp = client.put(f"{API}/config/tags/{tag['id']}", json={"color": "info"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["tag"]["color"] == "info"


class TestEveryMutationRequiresTheOrigin:
    MUTATIONS = [
        ("post", "/transactions/import"),
        ("post", "/transactions/import/1/commit"),
        ("post", "/transactions/import/1/discard"),
        ("post", "/transactions/import/1/retry"),
        ("delete", "/transactions/import/1"),
        ("post", "/transactions/conversions/1/stage"),
        ("delete", "/transactions/conversions/1"),
        ("patch", "/config/import-layouts/1"),
        ("delete", "/config/import-layouts/1"),
        ("patch", "/transactions/imported/1"),
        ("post", "/transactions/imported/1/preview"),
        ("post", "/transactions/imported/1/accept"),
        ("post", "/transactions/imported/1/duplicate"),
        ("post", "/transactions/imported/1/reset"),
        ("post", "/transactions/imported/1/book-into"),
        ("post", "/transactions/imported/1/leave-out"),
        ("post", "/transactions/imported/classify-again"),
        ("post", "/config/transaction-rules/1/apply"),
    ]

    @pytest.mark.parametrize("method,path", MUTATIONS)
    def test_refused_without_the_origin(self, ctx, method, path):
        app = _app(ctx)

        def _reject():
            raise HTTPException(403, "bad origin")

        app.dependency_overrides[verify_origin] = _reject
        resp = getattr(TestClient(app), method)(f"{API}{path}")
        assert resp.status_code == 403

    def test_the_reads_are_not_refused(self, ctx):
        app = _app(ctx)
        app.dependency_overrides[verify_origin] = lambda: (_ for _ in ()).throw(
            HTTPException(403, "bad origin"),
        )
        client = TestClient(app)
        assert client.get(f"{API}/transactions/imported").status_code == 200
        assert client.get(f"{API}/transactions/imported/summary").status_code == 200
        assert client.get(f"{API}/transactions/import").status_code == 200


# -----------------------------------------------------------------------------
# Statement conversion: any other file dropped on the Import page
# -----------------------------------------------------------------------------

STANDARD = "standard-csv"
CHECKING = "Example Checking 0042"
CHECKING_LABEL = "Example Bank checking CSV"
PDF_BYTES = b"%PDF-1.4\n% synthetic, never read in the web process\n"


def save_checking_layout(ctx, account=CHECKING):
    from istota.money.core.conversion import layouts
    from istota.money.core.conversion import store as conversion_store

    from . import statement_files as sf

    layout = layouts.validate_layout(sf.checking_layout(), sf.CHECKING_HEADER)
    with get_db(ctx.db_path) as conn:
        return conversion_store.save_layout(
            conn, signature=layouts.signature(",", sf.CHECKING_HEADER),
            label=CHECKING_LABEL, layout=layout, account=account,
        )


def drop(client, data, name):
    return client.post(
        f"{API}/transactions/import", files={"file": (name, data, "application/octet-stream")},
    )


def checking_bytes():
    from . import statement_files as sf

    return sf.checking_csv().encode()


def ofx_bytes():
    from . import statement_files as sf

    return sf.ofx_sgml().encode()


def conversion_rows(ctx):
    with get_db(ctx.db_path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM money_import_conversions")]


@pytest.fixture
def converting(ctx, framework) -> TestClient:
    """A client whose istota config has statement conversion on (the default)."""
    return TestClient(_app(ctx, framework))


class TestReceive:
    def test_an_amount_past_decimal_precision_is_not_a_server_error(self, converting):
        data = f"date,amount,description,account\n2026-11-03,{'1' * 29}.00,X,Y\n".encode()
        resp = drop(converting, data, "statement.csv")
        assert resp.status_code < 500, resp.text

    def test_a_native_file_still_answers_the_batch_shape(self, converting):
        body = upload(converting, [coffee()]).json()
        assert set(body) == {"status", "batch_id", "batch", "preview"}
        assert body["batch"]["conversion"] is None
        assert body["preview"]["conversion"] is None

    def test_a_saved_layout_file_answers_a_done_conversion(self, ctx, converting):
        layout_id = save_checking_layout(ctx)
        resp = drop(converting, checking_bytes(), "Checking.csv")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert set(body) == {"status", "conversion"}
        conversion = body["conversion"]
        assert (conversion["state"], conversion["method"]) == ("done", "layout")
        assert conversion["layout_id"] == layout_id
        assert conversion["label"] == CHECKING_LABEL
        assert conversion["account_hint"] == CHECKING
        assert conversion["accounts_in_file"] is False
        assert conversion["checks"]["rows"] == 5
        assert len(conversion["rows"]) == 5
        assert "source_blob" not in conversion and "csv_text" not in conversion
        assert conversion_rows(ctx)[0]["source_blob"] is None

    def test_an_ofx_file_answers_a_done_conversion(self, converting):
        conversion = drop(converting, ofx_bytes(), "statement.qfx").json()["conversion"]
        assert (conversion["state"], conversion["method"], conversion["kind"]) == (
            "done", "ofx", "ofx",
        )
        assert conversion["account_hint"] == "Example Bank …4821"

    def test_a_pdf_answers_pending_and_queues_a_request(self, ctx, converting, framework):
        from istota.money import convert_requests

        resp = drop(converting, PDF_BYTES, "November.pdf")
        assert resp.status_code == 200, resp.text
        conversion = resp.json()["conversion"]
        assert (conversion["state"], conversion["kind"]) == ("pending", "pdf")
        assert conversion["filename"] == "November.pdf"
        (stored_row,) = conversion_rows(ctx)
        assert stored_row["source_blob"] == PDF_BYTES
        assert convert_requests.pending_users(framework) == ["alice"]

    def test_a_bank_csv_with_no_saved_layout_goes_to_the_model(self, ctx, converting, framework):
        from istota.money import convert_requests

        conversion = drop(converting, checking_bytes(), "Checking.csv").json()["conversion"]
        assert (conversion["state"], conversion["kind"]) == ("pending", "delimited")
        assert convert_requests.pending_users(framework) == ["alice"]

    def test_a_workbook_with_no_saved_layout_goes_to_the_model(self, ctx, converting, framework):
        from istota.money import convert_requests

        from . import statement_files as sf

        data = sf.checking_xlsx()
        conversion = drop(converting, data, "Checking.xlsx").json()["conversion"]
        assert (conversion["state"], conversion["kind"]) == ("pending", "xlsx")
        (stored_row,) = conversion_rows(ctx)
        assert stored_row["source_blob"] == data
        assert convert_requests.pending_users(framework) == ["alice"]

    def test_a_workbook_with_a_saved_layout_answers_a_done_conversion(self, ctx, converting):
        from istota.money.core.conversion import layouts
        from istota.money.core.conversion import store as conversion_store

        from . import statement_files as sf

        layout = layouts.validate_layout(sf.xlsx_layout(), sf.CHECKING_HEADER)
        with get_db(ctx.db_path) as conn:
            conversion_store.save_layout(
                conn, signature=layouts.signature("xlsx", sf.CHECKING_HEADER),
                label="Example Bank checking XLSX", layout=layout, account=CHECKING,
            )
        resp = drop(converting, sf.checking_xlsx(), "Checking.xlsx")
        assert resp.status_code == 200, resp.text
        conversion = resp.json()["conversion"]
        assert (conversion["state"], conversion["method"], conversion["kind"]) == (
            "done", "layout", "xlsx",
        )
        assert conversion["checks"]["rows"] == 5

    def test_a_broken_workbook_is_422_and_keeps_nothing(self, ctx, converting):
        import io
        import zipfile

        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("xl/workbook.xml", "not a workbook")
        resp = drop(converting, out.getvalue(), "Checking.xlsx")
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"].startswith("This spreadsheet could not be read")
        assert conversion_rows(ctx) == []

    def test_conversion_switched_off_refuses_and_keeps_nothing(self, ctx, framework):
        framework.money.statement_conversion = False
        resp = drop(TestClient(_app(ctx, framework)), PDF_BYTES, "November.pdf")
        assert resp.status_code == 422
        error = resp.json()["error"]
        assert error.startswith("Statement conversion is turned off")
        assert "date, amount, description, account" in error
        assert conversion_rows(ctx) == []

    def test_a_fourth_waiting_conversion_is_429(self, ctx, converting):
        for n in range(3):
            assert drop(converting, PDF_BYTES, f"{n}.pdf").status_code == 200
        resp = drop(converting, PDF_BYTES, "3.pdf")
        assert resp.status_code == 429, resp.text
        assert len(conversion_rows(ctx)) == 3

    def test_a_done_conversion_does_not_count_toward_the_limit(self, ctx, converting):
        save_checking_layout(ctx)
        for _ in range(3):
            drop(converting, checking_bytes(), "Checking.csv")
        assert drop(converting, PDF_BYTES, "November.pdf").status_code == 200

    def test_a_positions_export_is_refused_as_not_transactions(self, ctx, converting):
        from pathlib import Path

        fixture = Path(__file__).parent / "fixtures" / "fidelity_positions_2026.csv"
        resp = drop(converting, fixture.read_bytes(), "Portfolio_Positions.csv")
        assert resp.status_code == 400, resp.text
        assert "positions source" in resp.json()["error"]
        assert "needs_model" not in resp.json()
        assert conversion_rows(ctx) == []


class TestConversionRoutes:
    def test_get_answers_the_conversion(self, ctx, converting):
        save_checking_layout(ctx)
        conversion_id = drop(converting, checking_bytes(), "Checking.csv").json()["conversion"]["id"]
        body = converting.get(f"{API}/transactions/conversions/{conversion_id}").json()
        assert body["conversion"]["id"] == conversion_id
        assert converting.get(f"{API}/transactions/conversions/999").status_code == 404

    def test_stage_previews_and_carries_the_conversion(self, ctx, converting):
        save_checking_layout(ctx)
        conversion_id = drop(converting, checking_bytes(), "Checking.csv").json()["conversion"]["id"]
        resp = converting.post(
            f"{API}/transactions/conversions/{conversion_id}/stage", json={"account": CHECKING},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["batch"]["source"] == STANDARD
        assert body["batch"]["filename"] == "Checking.csv"
        assert body["batch"]["conversion"]["method"] == "layout"
        assert body["preview"]["conversion"]["id"] == conversion_id
        assert body["preview"]["unmapped_accounts"][0]["source_account"] == CHECKING
        assert body["preview"]["counts"]["unmapped"] == 5

        again = converting.post(
            f"{API}/transactions/conversions/{conversion_id}/stage", json={"account": CHECKING},
        )
        assert again.status_code == 409
        assert "already staged" in again.json()["error"]

        batch_id = body["batch_id"]
        commit = converting.post(f"{API}/transactions/import/{batch_id}/commit", json={
            "account_mappings": [
                {"source_account": CHECKING, "ledgers": {"household": "Assets:Example:Checking"}},
            ],
        })
        assert commit.status_code == 200, commit.text
        recent = converting.get(f"{API}/transactions/import").json()["batches"]
        assert recent[0]["conversion"]["filename"] == "Checking.csv"
        assert "Assets:Example:Checking" in ledger_text(ctx, "household")

    def test_stage_with_the_sign_flipped(self, ctx, converting):
        save_checking_layout(ctx)
        config_store.create_import_account(
            ctx.db_path, source=STANDARD, source_account=CHECKING,
            ledgers={"household": "Assets:Example:Checking"},
        )
        conversion_id = drop(converting, checking_bytes(), "Checking.csv").json()["conversion"]["id"]
        body = converting.post(
            f"{API}/transactions/conversions/{conversion_id}/stage",
            json={"account": CHECKING, "flip_signs": True},
        ).json()
        amounts = {row["description"]: row["amount"] for row in body["preview"]["rows"]}
        assert amounts["Riverside Coffee 123"] == "4.50"
        assert amounts["Payroll Example Inc"] == "-2450.00"

    def test_stage_refuses_unknown_keys_and_bad_values(self, ctx, converting):
        save_checking_layout(ctx)
        conversion_id = drop(converting, checking_bytes(), "Checking.csv").json()["conversion"]["id"]
        url = f"{API}/transactions/conversions/{conversion_id}/stage"
        unknown = converting.post(url, json={"account": CHECKING, "db_path": "/tmp/x"})
        assert unknown.status_code == 400
        assert "db_path" in unknown.json()["error"]
        flip = converting.post(url, json={"account": CHECKING, "flip_signs": "yes"})
        assert (flip.status_code, flip.json()["field"]) == (400, "flip_signs")
        no_account = converting.post(url, json={})
        assert no_account.status_code == 422
        assert "account" in no_account.json()["error"]
        assert conversion_rows(ctx)[0]["state"] == "done"

    def test_stage_of_a_pending_conversion_is_409(self, converting):
        conversion_id = drop(converting, PDF_BYTES, "November.pdf").json()["conversion"]["id"]
        resp = converting.post(
            f"{API}/transactions/conversions/{conversion_id}/stage", json={"account": CHECKING},
        )
        assert resp.status_code == 409

    def test_a_model_layout_is_remembered_with_the_label_sent(self, ctx, converting):
        from istota.money.core.conversion import layouts
        from istota.money.core.conversion import store as conversion_store

        from . import statement_files as sf

        text = sf.checking_csv()
        layout = layouts.validate_layout(sf.checking_layout(), sf.CHECKING_HEADER)
        result = layouts.apply_layout(layouts.TextFile("utf-8-sig", ",", text), layout)
        result.method = "model_layout"
        result.layout_json = layouts.layout_to_json(layout)
        result.signature = layouts.signature(",", sf.CHECKING_HEADER)
        result.label = CHECKING_LABEL
        with get_db(ctx.db_path) as conn:
            conversion_id = conversion_store.create_conversion(
                conn, filename="Checking.csv", data=text.encode(), kind="delimited",
                result=result,
            )
        resp = converting.post(
            f"{API}/transactions/conversions/{conversion_id}/stage",
            json={"account": CHECKING, "remember_layout": True, "layout_label": "My checking"},
        )
        assert resp.status_code == 200, resp.text
        (saved,) = converting.get(f"{API}/config/import-layouts").json()["layouts"]
        assert (saved["label"], saved["account"]) == ("My checking", CHECKING)
        again = drop(converting, text.encode(), "Checking.csv").json()["conversion"]
        assert (again["method"], again["account_hint"]) == ("layout", CHECKING)

    def test_the_csv_download(self, ctx, converting):
        from istota.money.core.importers import standard_csv

        save_checking_layout(ctx)
        conversion_id = drop(
            converting, checking_bytes(), "Checking (Nov).csv",
        ).json()["conversion"]["id"]
        resp = converting.get(f"{API}/transactions/conversions/{conversion_id}/csv")
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == "text/csv; charset=utf-8"
        assert resp.headers["x-content-type-options"] == "nosniff"
        disposition = resp.headers["content-disposition"]
        assert disposition.startswith('attachment; filename="')
        filename = disposition.split("=", 1)[1].strip('"')
        assert filename.endswith(".standard.csv")
        assert "(" not in filename and " " not in filename
        parsed = standard_csv.parse_standard_csv_text(resp.text, default_account=CHECKING)
        assert len(parsed.rows) == 5 and parsed.errors == []

    def test_the_csv_download_takes_the_account_and_the_flip(self, ctx, converting):
        from istota.money.core.importers import standard_csv

        save_checking_layout(ctx, account="")
        conversion_id = drop(converting, checking_bytes(), "Checking.csv").json()["conversion"]["id"]
        url = f"{API}/transactions/conversions/{conversion_id}/csv"

        bare = standard_csv.parse_standard_csv_text(converting.get(url).text)
        assert bare.rows == [] and {e.column for e in bare.errors} == {"account"}

        resp = converting.get(url, params={"account": CHECKING, "flip_signs": "true"})
        assert resp.status_code == 200, resp.text
        parsed = standard_csv.parse_standard_csv_text(resp.text)
        assert parsed.errors == []
        assert {row.account_name for row in parsed.rows} == {CHECKING}
        amounts = {row.description: format(row.amount, "f") for row in parsed.rows}
        assert amounts["Riverside Coffee 123"] == "4.50"
        assert amounts["Payroll Example Inc"] == "-2450.00"

        refused = converting.get(url, params={"account": "two\nlines"})
        assert refused.status_code == 422
        assert conversion_rows(ctx)[0]["state"] == "done"

    def test_the_csv_of_a_pending_conversion_is_409(self, converting):
        conversion_id = drop(converting, PDF_BYTES, "November.pdf").json()["conversion"]["id"]
        resp = converting.get(f"{API}/transactions/conversions/{conversion_id}/csv")
        assert resp.status_code == 409

    def test_delete_cancels_and_a_staged_one_is_refused(self, ctx, converting):
        pending = drop(converting, PDF_BYTES, "November.pdf").json()["conversion"]["id"]
        resp = converting.delete(f"{API}/transactions/conversions/{pending}")
        assert (resp.status_code, resp.json()["removed"]) == (200, True)
        assert converting.get(f"{API}/transactions/conversions/{pending}").status_code == 404
        assert converting.delete(f"{API}/transactions/conversions/{pending}").status_code == 404

        save_checking_layout(ctx)
        done = drop(converting, checking_bytes(), "Checking.csv").json()["conversion"]["id"]
        converting.post(
            f"{API}/transactions/conversions/{done}/stage", json={"account": CHECKING},
        )
        assert converting.delete(f"{API}/transactions/conversions/{done}").status_code == 409


class TestLayoutRoutes:
    def test_list_rename_and_delete(self, ctx, converting):
        layout_id = save_checking_layout(ctx)
        (listed,) = converting.get(f"{API}/config/import-layouts").json()["layouts"]
        assert listed == {
            "id": layout_id, "label": CHECKING_LABEL, "account": CHECKING,
            "created_at": listed["created_at"], "last_used_at": None, "use_count": 0,
        }
        resp = converting.patch(
            f"{API}/config/import-layouts/{layout_id}",
            json={"label": "Joint checking", "account": "Example Joint 0042"},
        )
        assert resp.status_code == 200, resp.text
        assert (resp.json()["layout"]["label"], resp.json()["layout"]["account"]) == (
            "Joint checking", "Example Joint 0042",
        )
        assert "layout_json" not in resp.json()["layout"]
        resp = converting.delete(f"{API}/config/import-layouts/{layout_id}")
        assert resp.json()["removed"] is True
        assert converting.get(f"{API}/config/import-layouts").json()["layouts"] == []
        assert converting.delete(f"{API}/config/import-layouts/{layout_id}").status_code == 404

    def test_patch_refusals(self, ctx, converting):
        layout_id = save_checking_layout(ctx)
        url = f"{API}/config/import-layouts/{layout_id}"
        assert converting.patch(url, json={"layout_json": "{}"}).status_code == 400
        wrong_type = converting.patch(url, json={"label": 3})
        assert (wrong_type.status_code, wrong_type.json()["field"]) == (400, "label")
        assert converting.patch(url, json={"label": "two\nlines"}).status_code == 422
        assert converting.patch(
            f"{API}/config/import-layouts/999", json={"label": "x"},
        ).status_code == 404
        (listed,) = converting.get(f"{API}/config/import-layouts").json()["layouts"]
        assert listed["label"] == CHECKING_LABEL
