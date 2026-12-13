"""The money classifier's hand-off: a commit queues a request, the daemon's
gate answers it.

The completer is the one seam replaced: a plain function returning canned
text, patched in where `executor.build_narrow_completer` would build the real
one. The user's money database and ledger are real, through the module
loader, and the framework database holds the requests. Every merchant,
account and figure is invented.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta, timezone

import pytest

from istota import db
from istota.config import Config, MoneyModuleConfig, UserConfig
from istota.money import classify_requests, config_store, ledger_files
from istota.money._loader import resolve_for_user
from istota.money.core import intake
from istota.money.core.transactions import load_import_rules
from istota.money.db import get_db

from .fullview_export import Row, write_fullview_csv

SOURCE = "fidelity-fullview-csv"
CARD = "Everyday Card (Example Bank)"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_MONEY_SKIP_DEFAULT_SEED", "1")
    mount = tmp_path / "mount"
    mount.mkdir()
    cfg = Config(
        workspace_path=mount, users={"alice": UserConfig(), "bob": UserConfig()},
        bot_name="Istota", db_path=tmp_path / "istota.db",
    )
    cfg.temp_dir = tmp_path / "temp"
    db.init_db(cfg.db_path)
    return cfg


def _ctx(config, user="alice"):
    ctx = resolve_for_user(user, config)
    if not any(entry["path"].exists() for entry in ctx.ledgers):
        ledger_files.create_ledger(ctx, "household")
        ctx = resolve_for_user(user, config)
    assert [entry["name"] for entry in ctx.ledgers] == ["household"]
    if not config_store.list_import_accounts(ctx.db_path):
        config_store.create_import_account(
            ctx.db_path, source=SOURCE, source_account=CARD, label="Everyday card",
            ledgers={"household": "Liabilities:Example:Everyday"},
        )
    return ctx


def _commit(config, tmp_path, rows, user="alice", model_pass=True, name="t.csv"):
    ctx = _ctx(config, user)
    path = write_fullview_csv(tmp_path / f"{user}-{name}", rows)
    loaded, _ = load_import_rules(ctx.db_path, "household", SOURCE)
    with get_db(ctx.db_path) as conn:
        staged = intake.stage_file(conn, path)
        intake.commit_batch(
            conn, staged.batch_id, ledgers=ctx.ledgers,
            routes=config_store.list_ledger_settings(ctx.db_path),
            accounts=config_store.list_import_accounts(ctx.db_path),
            rules=loaded.rules, categories=loaded.categories, model_pass=model_pass,
        )
    return ctx, staged.batch_id


def unknown(description, day):
    return Row(description, f"Dec-{day:02d}-2026", "Uncharted", "Nothing Known", "EXPENSE",
               CARD, "-3.00")


class Scripted:
    """Answers every row it is sent with one category, recording each prompt."""

    def __init__(self, category_id=None, *, fail=False):
        self.category_id = category_id
        self.fail = fail
        self.prompts: list[str] = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if self.fail:
            return None
        lines = sorted({int(n) for n in re.findall(r"^line (\d+):", prompt, re.M)})
        return json.dumps({"rows": [
            {"line": n, "category_id": self.category_id, "tags": [], "payee": f"Payee {n}",
             "keyword": None, "confidence": 0.95, "reason": "invented"}
            for n in lines
        ]})


@pytest.fixture
def scripted(monkeypatch):
    holder = {}

    def _build(config, **kwargs):
        holder["kwargs"] = kwargs
        return holder["completer"]

    monkeypatch.setattr("istota.executor.build_narrow_completer", _build)
    return holder


def _groceries(ctx):
    return next(
        c.id for c in config_store.load_categories(ctx.db_path).values()
        if c.account == "Expenses:Food:Groceries"
    )


def _requests(config, prefix="request:"):
    with db.get_db(config.db_path) as conn:
        return {r["key"]: json.loads(r["value"]) for r in conn.execute(
            "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ?",
            (classify_requests.NAMESPACE, prefix + "%"),
        )}


def _rows(ctx):
    with get_db(ctx.db_path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM money_transactions ORDER BY id")]


def _batch(ctx, batch_id):
    with get_db(ctx.db_path) as conn:
        row = dict(conn.execute(
            "SELECT * FROM money_import_batches WHERE id = ?", (batch_id,)).fetchone())
    row["counts"] = json.loads(row["counts_json"])
    return row


def _run_gate(config):
    spawned = []

    def spawn(name, fn):
        spawned.append(name)
        fn()
        return True

    classify_requests.poll_money_classify_requests(config, spawn)
    return spawned


class TestQueue:
    def test_commit_with_the_pass_marks_rows_and_batch_pending(self, config, tmp_path):
        ctx, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)])
        assert [r["model_state"] for r in _rows(ctx)] == ["pending"]
        assert _batch(ctx, batch_id)["model_state"] == "pending"

    def test_commit_without_the_pass_marks_nothing(self, config, tmp_path):
        ctx, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)], model_pass=False)
        assert [r["model_state"] for r in _rows(ctx)] == [""]
        assert _batch(ctx, batch_id)["model_state"] == ""

    def test_queue_writes_one_request_naming_its_user(self, config, tmp_path):
        _, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)])
        key = classify_requests.queue_classification(config, "alice", batch_id)
        assert _requests(config) == {key: {"user_id": "alice", "batch_id": batch_id,
                                           "at": _requests(config)[key]["at"]}}

    def test_batch_ids_of_two_users_do_not_collide(self, config, tmp_path):
        _, a = _commit(config, tmp_path, [unknown("Mystery Shop", 3)], user="alice")
        _, b = _commit(config, tmp_path, [unknown("Mystery Shop", 3)], user="bob")
        assert a == b
        classify_requests.queue_classification(config, "alice", a)
        classify_requests.queue_classification(config, "bob", b)
        assert len(_requests(config)) == 2

    def test_the_classifier_off_queues_nothing(self, config, tmp_path):
        config.money = MoneyModuleConfig(classifier=False)
        _, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)])
        assert classify_requests.queue_classification(config, "alice", batch_id) is None
        assert _requests(config) == {}

    def test_a_fourth_request_merges_into_the_pending_ones(self, config, tmp_path, scripted):
        batches = []
        for n in range(4):
            ctx, batch_id = _commit(config, tmp_path, [unknown(f"Shop {n}", n + 1)],
                                    name=f"{n}.csv")
            batches.append(batch_id)
            classify_requests.queue_classification(config, "alice", batch_id)
        assert len(_requests(config)) == classify_requests.MAX_PENDING_PER_USER

        scripted["completer"] = Scripted(_groceries(ctx))
        _run_gate(config)
        assert _requests(config) == {}
        assert [r["model_state"] for r in _rows(ctx)] == ["done"] * 4
        assert _batch(ctx, batches[-1])["model_state"] == "done"


class TestTheRun:
    def test_the_gate_classifies_rebooks_and_answers(self, config, tmp_path, scripted):
        ctx, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)])
        key = classify_requests.queue_classification(config, "alice", batch_id)
        ledger = ctx.ledgers[0]["path"]
        assert "Expenses:Uncategorized" in ledger.read_text()
        scripted["completer"] = Scripted(_groceries(ctx))

        assert _run_gate(config) == ["money-classify-request:alice"]

        kwargs = scripted["kwargs"]
        assert kwargs["source_type"] == "money"
        assert kwargs["origin"] == "money_classifier"
        assert kwargs["label"] == "Money transaction classifier"
        assert kwargs["model"] == config.money.classifier_model
        assert kwargs["timeout"] == config.money.classifier_timeout_seconds
        row = _rows(ctx)[0]
        assert row["class_method"] == "model"
        assert row["payee"] == "Payee 1"
        text = ledger.read_text()
        assert "Expenses:Food:Groceries" in text
        assert '"Payee 1"' in text
        assert _requests(config) == {}
        assert set(_requests(config, "answered:")) == {key.replace("request:", "answered:")}
        batch = _batch(ctx, batch_id)
        assert batch["model_state"] == "done"
        assert batch["counts"]["model"]["updated"] == 1

    def test_the_prompt_carries_the_label_and_no_account_string(self, config, tmp_path, scripted):
        _, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)])
        classify_requests.queue_classification(config, "alice", batch_id)
        scripted["completer"] = completer = Scripted(None)
        _run_gate(config)
        assert "Everyday card" in completer.prompts[0]
        assert CARD not in completer.prompts[0]
        assert "Liabilities:" not in completer.prompts[0]

    def test_a_row_a_hint_classified_before_hints_is_no_example(self, config, tmp_path, scripted):
        ctx = _ctx(config)
        rule = config_store.create_transaction_rule(
            ctx.db_path, source=SOURCE,
            conditions=[{"field": "category", "op": "iexact", "value": "Uncharted"}],
            actions=[{"type": "category", "category_id": _groceries(ctx)}],
        )
        _commit(config, tmp_path, [unknown("Corner Bakery", 2)], model_pass=False, name="a.csv")
        fields = {k: rule[k] for k in ("name", "source", "priority", "enabled", "note",
                                       "conditions", "actions")}
        config_store.update_transaction_rule(ctx.db_path, rule["id"], **fields, hint=True)
        with get_db(ctx.db_path) as conn:
            # As a row stored before hints existed: its rule is a hint only now.
            conn.execute("UPDATE money_transactions SET firm_slots_json = NULL")
        _, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 9)], name="b.csv")
        classify_requests.queue_classification(config, "alice", batch_id)
        scripted["completer"] = completer = Scripted(None)
        _run_gate(config)
        assert "Mystery Shop" in completer.prompts[0]
        assert "Corner Bakery" not in completer.prompts[0]

    def test_the_row_cap_continues_on_the_next_tick(self, config, tmp_path, scripted):
        config.money = MoneyModuleConfig(classifier_max_rows=2)
        ctx, batch_id = _commit(
            config, tmp_path, [unknown(f"Shop {n}", n + 1) for n in range(3)])
        classify_requests.queue_classification(config, "alice", batch_id)
        scripted["completer"] = Scripted(_groceries(ctx))

        _run_gate(config)
        assert [r["model_state"] for r in _rows(ctx)] == ["done", "done", "pending"]
        assert len(_requests(config)) == 1
        batch = _batch(ctx, batch_id)
        assert batch["model_state"] == "pending"
        assert batch["counts"]["model"]["pending"] == 1

        _run_gate(config)
        assert [r["model_state"] for r in _rows(ctx)] == ["done"] * 3
        assert _requests(config) == {}
        assert _batch(ctx, batch_id)["model_state"] == "done"

    def test_rows_are_sent_in_chunks(self, config, tmp_path, scripted, monkeypatch):
        monkeypatch.setattr(classify_requests, "CHUNK_ROWS", 2)
        ctx, batch_id = _commit(
            config, tmp_path, [unknown(f"Shop {n}", n + 1) for n in range(5)])
        classify_requests.queue_classification(config, "alice", batch_id)
        scripted["completer"] = completer = Scripted(_groceries(ctx))
        _run_gate(config)
        assert len(completer.prompts) == 3

    def test_a_restart_continues_rather_than_repeats(self, config, tmp_path, scripted):
        ctx, batch_id = _commit(
            config, tmp_path, [unknown("Shop One", 1), unknown("Shop Two", 2)])
        classify_requests.queue_classification(config, "alice", batch_id)
        first = _rows(ctx)[0]
        # A run that died after its first row: the row is done, the batch
        # still says running, and the request is still there.
        with get_db(ctx.db_path) as conn:
            conn.execute("UPDATE money_transactions SET model_state = 'done' WHERE id = ?",
                         (first["id"],))
            conn.execute("UPDATE money_import_batches SET model_state = 'running'")
        scripted["completer"] = completer = Scripted(_groceries(ctx))

        _run_gate(config)
        assert len(completer.prompts) == 1
        assert "Shop One" not in completer.prompts[0]
        assert "Shop Two" in completer.prompts[0]
        assert _requests(config) == {}
        assert _batch(ctx, batch_id)["model_state"] == "done"

    def test_a_failed_completer_marks_the_rows_failed(self, config, tmp_path, scripted):
        ctx, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)])
        classify_requests.queue_classification(config, "alice", batch_id)
        scripted["completer"] = Scripted(fail=True)

        _run_gate(config)
        row = _rows(ctx)[0]
        assert row["model_state"] == "failed"
        assert row["class_method"] == "none"
        assert "uncategorized" in json.loads(row["review_flags_json"])
        # Still booked by the deterministic pass.
        assert "Expenses:Uncategorized" in ctx.ledgers[0]["path"].read_text()
        assert _requests(config) == {}
        batch = _batch(ctx, batch_id)
        assert batch["model_state"] == "failed"
        assert batch["counts"]["model"]["failed"] == 1

    def test_a_raising_completer_is_a_failed_chunk(self, config, tmp_path, scripted):
        ctx, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)])
        classify_requests.queue_classification(config, "alice", batch_id)

        def boom(prompt):
            raise RuntimeError("provider down")

        scripted["completer"] = boom
        _run_gate(config)
        assert _rows(ctx)[0]["model_state"] == "failed"

    def test_the_classifier_switched_off_after_queueing_sends_nothing(
        self, config, tmp_path, scripted,
    ):
        ctx, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)])
        classify_requests.queue_classification(config, "alice", batch_id)
        config.money = MoneyModuleConfig(classifier=False)
        scripted["completer"] = completer = Scripted(None)

        _run_gate(config)
        assert completer.prompts == []
        assert _rows(ctx)[0]["model_state"] == ""
        assert _batch(ctx, batch_id)["model_state"] == ""
        assert _requests(config) == {}

    def test_rows_of_an_import_being_undone_are_not_sent(self, config, tmp_path, scripted):
        ctx, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)])
        classify_requests.queue_classification(config, "alice", batch_id)
        with get_db(ctx.db_path) as conn:
            conn.execute("UPDATE money_import_batches SET state = 'undoing' WHERE id = ?",
                         (batch_id,))
        scripted["completer"] = completer = Scripted(_groceries(ctx))

        _run_gate(config)
        assert completer.prompts == []
        assert _rows(ctx)[0]["model_state"] == "pending"
        # Nothing is left that a run would send, so the request is answered.
        assert _requests(config) == {}

    def test_one_run_per_user(self, config, tmp_path, scripted):
        _, a = _commit(config, tmp_path, [unknown("Shop A", 1)], name="a.csv")
        _, b = _commit(config, tmp_path, [unknown("Shop B", 2)], name="b.csv")
        classify_requests.queue_classification(config, "alice", a)
        classify_requests.queue_classification(config, "alice", b)
        _, c = _commit(config, tmp_path, [unknown("Shop C", 3)], user="bob")
        classify_requests.queue_classification(config, "bob", c)
        scripted["completer"] = Scripted(None)
        assert sorted(_run_gate(config)) == [
            "money-classify-request:alice", "money-classify-request:bob",
        ]

    def test_the_gate_spawns_nothing_when_idle(self, config):
        assert _run_gate(config) == []


class TestTheSchedulerGate:
    def test_a_live_run_for_the_user_is_not_doubled(self, config, tmp_path):
        from istota import scheduler

        _, batch_id = _commit(config, tmp_path, [unknown("Mystery Shop", 3)])
        classify_requests.queue_classification(config, "alice", batch_id)
        release = threading.Event()
        holder = threading.Thread(target=release.wait, daemon=True)
        holder.start()
        inflight = {"money-classify-request:alice": holder}
        try:
            scheduler.poll_money_classify_requests(config, inflight)
            assert inflight["money-classify-request:alice"] is holder
        finally:
            release.set()
            holder.join(timeout=5)

    def test_the_gate_is_in_the_daemon_table(self, config):
        from istota import scheduler

        gates = scheduler.build_interval_gates(
            config, pool=None, background_checks={}, doctor_state={},
            pressure_state={}, backup_state={},
        )
        assert "money-classify-request" in {g.name for g in gates}


class TestTheAnswerSweep:
    def test_answers_older_than_a_day_go(self, config):
        now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        old = (now - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S")
        fresh = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        with db.get_db(config.db_path) as conn:
            for key, user, at in (
                ("answered:alice:1", "alice", old),
                ("answered:alice:2", "alice", fresh),
                ("answered:bob:1", "bob", old),
                ("request:alice:3", "alice", old),
            ):
                conn.execute(
                    "INSERT INTO shared_kv(namespace, key, value, written_by, updated_at)"
                    " VALUES (?, ?, ?, 'daemon', ?)",
                    (classify_requests.NAMESPACE, key,
                     json.dumps({"user_id": user, "batch_id": 1}), at),
                )
        assert classify_requests.sweep_answered(config, "alice", now=now) == 1
        with db.get_db(config.db_path) as conn:
            keys = {r[0] for r in conn.execute(
                "SELECT key FROM shared_kv WHERE namespace = ?", (classify_requests.NAMESPACE,))}
        assert keys == {"answered:alice:2", "answered:bob:1", "request:alice:3"}
