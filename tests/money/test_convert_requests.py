"""Statement conversion's hand-off: a pending conversion queues a request, the
daemon's gate converts it with the model.

The completer is the one seam replaced: a plain function returning canned
text, patched in where `executor.build_narrow_completer` would build the real
one. The user's money database is real, through the module loader, and the
framework database holds the requests. Every bank, merchant, account and
figure is invented.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from istota import db
from istota.config import Config, MoneyModuleConfig, UserConfig
from istota.money import convert_requests, kv_requests
from istota.money._loader import resolve_for_user
from istota.money.core.conversion import convert, layouts, store
from istota.money.db import get_db
from istota.sandbox.kv_namespaces import is_reserved_namespace

from . import statement_files as sf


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


def layout_reply(layout: dict, hint="Example Bank ...0042") -> str:
    model_layout = {k: v for k, v in layout.items() if k != "encoding"}
    return json.dumps({
        "layout": model_layout, "label": "Example Bank checking CSV", "account_hint": hint,
    })


class Scripted:
    """Answers each call with the next reply (the last one repeating),
    recording every prompt."""

    def __init__(self, *replies, on_call=None):
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.on_call = on_call

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if self.on_call is not None:
            self.on_call()
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


@pytest.fixture
def scripted(monkeypatch):
    holder = {}

    def _build(config, **kwargs):
        holder.setdefault("kwargs", []).append(kwargs)
        return holder["completer"]

    monkeypatch.setattr("istota.executor.build_narrow_completer", _build)
    return holder


def _db_path(config, user="alice"):
    return resolve_for_user(user, config).db_path


def _pending(config, data: bytes, user="alice", kind="delimited") -> int:
    with get_db(_db_path(config, user)) as conn:
        return store.create_conversion(conn, filename="Checking.csv", data=data, kind=kind)


def _checking() -> bytes:
    return sf.checking_csv().encode("utf-8")


def _conversion(config, conversion_id, user="alice") -> dict:
    with get_db(_db_path(config, user)) as conn:
        return store.get_conversion(conn, conversion_id)


def _requests(config, prefix="request:"):
    with db.get_db(config.db_path) as conn:
        return {r["key"]: json.loads(r["value"]) for r in conn.execute(
            "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ?",
            (convert_requests.NAMESPACE, prefix + "%"),
        )}


def _run_gate(config):
    spawned = []

    def spawn(name, fn):
        spawned.append(name)
        fn()
        return True

    convert_requests.poll_money_convert_requests(config, spawn)
    return spawned


class TestQueue:
    def test_queue_writes_one_request_naming_its_user_and_conversion(self, config):
        conversion_id = _pending(config, _checking())
        key = convert_requests.queue_conversion(config, "alice", conversion_id)
        assert key == f"request:alice:{conversion_id}"
        request = _requests(config)[key]
        assert request["user_id"] == "alice"
        assert request["conversion_id"] == conversion_id

    def test_a_fourth_request_is_refused_but_its_conversion_still_runs(self, config, scripted):
        ids = [_pending(config, _checking()) for _ in range(4)]
        keys = [convert_requests.queue_conversion(config, "alice", i) for i in ids]
        assert keys[3] is None
        assert all(keys[:3])
        scripted["completer"] = Scripted(layout_reply(sf.checking_layout()))
        _run_gate(config)
        assert [_conversion(config, i)["state"] for i in ids] == ["done"] * 4

    def test_conversion_off_queues_nothing(self, config):
        config.money = MoneyModuleConfig(statement_conversion=False)
        assert convert_requests.queue_conversion(config, "alice", 1) is None
        assert _requests(config) == {}

    def test_the_namespace_is_reserved_from_the_model(self):
        assert is_reserved_namespace(convert_requests.NAMESPACE)


class TestTheRun:
    def test_the_gate_converts_a_pending_file_and_answers(self, config, scripted):
        conversion_id = _pending(config, _checking())
        key = convert_requests.queue_conversion(config, "alice", conversion_id)
        scripted["completer"] = Scripted(layout_reply(sf.checking_layout()))

        assert _run_gate(config) == ["money-convert-request:alice"]

        (kwargs,) = scripted["kwargs"]
        assert kwargs["source_type"] == "money"
        assert kwargs["origin"] == "money_statement_conversion"
        assert kwargs["label"] == "Money statement conversion"
        assert kwargs["model"] == config.money.statement_model == "general"
        assert kwargs["timeout"] == config.money.statement_timeout_seconds
        row = _conversion(config, conversion_id)
        assert row["state"] == "done"
        assert row["method"] == "model_layout"
        assert row["source_blob"] is None
        assert row["signature"] == layouts.signature(",", sf.CHECKING_HEADER)
        assert row["label"] == "Example Bank checking CSV"
        checks = json.loads(row["checks_json"])
        assert checks["rows"] == 5
        assert checks["account_hint"] == "Example Bank ...0042"
        assert checks["balance_check"] == "consistent"
        assert _requests(config) == {}
        assert set(_requests(config, "answered:")) == {key.replace("request:", "answered:")}

    def test_the_layout_staged_converts_the_next_file_with_no_model(
        self, config, scripted, tmp_path,
    ):
        conversion_id = _pending(config, _checking())
        convert_requests.queue_conversion(config, "alice", conversion_id)
        scripted["completer"] = Scripted(layout_reply(sf.checking_layout()))
        _run_gate(config)
        with get_db(_db_path(config)) as conn:
            batch = store.stage_conversion(conn, conversion_id, account="Example Bank ...0042")
            assert batch.batch_id
            path = sf.write(tmp_path / "next.csv", sf.checking_csv())
            again = convert.convert_deterministic(conn, path, convert.DELIMITED)
        assert again is not None
        assert again.method == "layout"
        assert again.account_hint == "Example Bank ...0042"

    def test_a_pending_workbook_is_read_from_its_stored_bytes(self, config, scripted, tmp_path):
        conversion_id = _pending(config, sf.checking_xlsx(), kind=convert.XLSX)
        convert_requests.queue_conversion(config, "alice", conversion_id)
        scripted["completer"] = Scripted(layout_reply(sf.xlsx_layout()))
        _run_gate(config)
        row = _conversion(config, conversion_id)
        assert (row["state"], row["method"]) == ("done", "model_layout")
        assert row["source_blob"] is None
        assert row["signature"] == layouts.signature("xlsx", sf.CHECKING_HEADER)
        assert json.loads(row["checks_json"])["rows"] == 5
        with get_db(_db_path(config)) as conn:
            store.stage_conversion(conn, conversion_id, account="Example Bank ...0042")
            path = tmp_path / "December.xlsx"
            path.write_bytes(sf.checking_xlsx())
            again = convert.convert_deterministic(conn, path, convert.XLSX)
        assert again is not None and again.method == "layout"

    def test_two_bad_answers_fail_the_conversion(self, config, scripted):
        conversion_id = _pending(config, _checking())
        convert_requests.queue_conversion(config, "alice", conversion_id)
        scripted["completer"] = Scripted("no idea")
        _run_gate(config)
        row = _conversion(config, conversion_id)
        assert row["state"] == "failed"
        assert row["error"] == "Could not work out this file's columns"
        assert row["source_blob"] is None
        assert _requests(config) == {}

    def test_no_answer_is_logged_per_attempt_without_a_value(self, config, scripted, caplog):
        conversion_id = _pending(config, _checking())
        convert_requests.queue_conversion(config, "alice", conversion_id)
        scripted["completer"] = Scripted(None)
        with caplog.at_level(logging.INFO, logger="istota.money"):
            _run_gate(config)
        assert _conversion(config, conversion_id)["error"] == "The model did not answer; try again"
        failed = [r.getMessage() for r in caplog.records if "money_convert_model_failed" in r.getMessage()]
        assert failed == [
            f"money_convert_model_failed user=alice conversion={conversion_id} attempt=1",
            f"money_convert_model_failed user=alice conversion={conversion_id} attempt=2",
        ]
        assert any(
            f"money_convert_failed user=alice conversion={conversion_id} reason=model_no_answer"
            == r.getMessage() for r in caplog.records
        )
        assert "Riverside" not in caplog.text
        assert "Checking.csv" not in caplog.text

    def test_one_failed_conversion_does_not_stop_the_next(self, config, scripted):
        bad = _pending(config, b"\x00\x01binary\x02")
        good = _pending(config, _checking())
        convert_requests.queue_conversion(config, "alice", good)
        scripted["completer"] = Scripted(layout_reply(sf.checking_layout()))
        _run_gate(config)
        assert _conversion(config, bad)["state"] == "failed"
        assert _conversion(config, bad)["error"].startswith("Not a file Istota can read")
        assert _conversion(config, good)["state"] == "done"

    def test_an_unexpected_error_fails_that_conversion_plainly(
        self, config, scripted, monkeypatch,
    ):
        conversion_id = _pending(config, _checking())
        convert_requests.queue_conversion(config, "alice", conversion_id)

        def explode(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(convert, "convert_with_model", explode)
        scripted["completer"] = Scripted("unused")
        _run_gate(config)
        row = _conversion(config, conversion_id)
        assert row["state"] == "failed"
        assert row["error"] == "Conversion failed"
        assert _requests(config) == {}

    def test_a_conversion_cancelled_during_its_run_takes_nothing(self, config, scripted):
        conversion_id = _pending(config, _checking())
        convert_requests.queue_conversion(config, "alice", conversion_id)

        def cancel():
            with get_db(_db_path(config)) as conn:
                store.delete_conversion(conn, conversion_id)

        scripted["completer"] = Scripted(layout_reply(sf.checking_layout()), on_call=cancel)
        result = convert_requests.answer_user(config, "alice")
        assert result.dropped == 1 and result.done == 0
        with get_db(_db_path(config)) as conn:
            with pytest.raises(store.ConversionNotFound):
                store.get_conversion(conn, conversion_id)
        assert _requests(config) == {}

    def test_a_restart_puts_a_running_conversion_back_and_converts_it(self, config, scripted):
        conversion_id = _pending(config, _checking())
        convert_requests.queue_conversion(config, "alice", conversion_id)
        with get_db(_db_path(config)) as conn:
            assert store.claim_pending(conn)["id"] == conversion_id
        assert _conversion(config, conversion_id)["state"] == "running"
        scripted["completer"] = Scripted(layout_reply(sf.checking_layout()))
        result = convert_requests.answer_user(config, "alice")
        assert result.requeued == 1 and result.done == 1
        assert _conversion(config, conversion_id)["state"] == "done"

    def test_a_pending_pdf_is_read_from_the_daemons_staging_directory(
        self, config, scripted, monkeypatch,
    ):
        from istota.money import config_store

        config_store.create_import_account(
            _db_path(config), source="standard-csv", source_account="Rewards card 4821",
            label="Rewards card",
        )
        config.money = MoneyModuleConfig(statement_max_pages=12)
        seen = []

        def page_texts(path, *, max_pages):
            seen.append({
                "path": path, "bytes": path.read_bytes(), "max_pages": max_pages,
                "mode": path.parent.stat().st_mode & 0o777,
            })
            return sf.card_statement_pages()

        monkeypatch.setattr("istota.money.core.conversion.pdf_text.page_texts", page_texts)
        data = b"%PDF-1.7 an invented card statement"
        conversion_id = _pending(config, data, kind=convert.PDF)
        convert_requests.queue_conversion(config, "alice", conversion_id)
        scripted["completer"] = Scripted(
            sf.rows_reply(sf.card_statement_rows(), summary=sf.card_summary()),
        )

        _run_gate(config)

        (call,) = seen
        staging = config.temp_dir.resolve() / ".money-convert"
        assert call["path"].parent == staging
        assert call["bytes"] == data
        assert call["max_pages"] == 12
        assert call["mode"] == 0o700
        assert list(staging.iterdir()) == []
        row = _conversion(config, conversion_id)
        assert row["state"] == "done"
        assert row["method"] == "pdf"
        assert row["source_blob"] is None
        checks = json.loads(row["checks_json"])
        assert checks["rows"] == 5
        assert checks["pages"] == 2
        assert checks["reconciliation"]["state"] == "reconciled"
        assert checks["account_hint"] == "Rewards card 4821"
        assert _requests(config) == {}

    def test_a_pdf_with_too_many_pages_fails_without_a_call(self, config, scripted, monkeypatch):
        from istota.money.core.conversion import pdf_text
        from istota.money.core.conversion.result import ConversionError

        def page_texts(path, *, max_pages):
            raise ConversionError(pdf_text.too_many_pages(max_pages), reason="pdf_too_many_pages")

        monkeypatch.setattr("istota.money.core.conversion.pdf_text.page_texts", page_texts)
        conversion_id = _pending(config, b"%PDF-1.7", kind=convert.PDF)
        convert_requests.queue_conversion(config, "alice", conversion_id)
        scripted["completer"] = completer = Scripted("unused")
        _run_gate(config)
        assert completer.prompts == []
        row = _conversion(config, conversion_id)
        assert row["state"] == "failed"
        assert "30 pages" in row["error"]
        assert list((config.temp_dir.resolve() / ".money-convert").iterdir()) == []

    def test_conversion_switched_off_fails_what_waits_without_a_call(self, config, scripted):
        waiting = _pending(config, _checking())
        running = _pending(config, _checking())
        convert_requests.queue_conversion(config, "alice", waiting)
        with get_db(_db_path(config)) as conn:
            store.claim_pending(conn)
        config.money = MoneyModuleConfig(statement_conversion=False)
        scripted["completer"] = completer = Scripted("unused")
        _run_gate(config)
        assert completer.prompts == []
        for conversion_id in (waiting, running):
            row = _conversion(config, conversion_id)
            assert row["state"] == "failed"
            assert row["error"] == "Statement conversion is turned off"
        assert _requests(config) == {}

    def test_a_removed_users_request_is_answered(self, config):
        kv_requests.queue_request(
            config, convert_requests.NAMESPACE, "carol", 1, {"conversion_id": 1},
            max_pending=3,
        )
        assert _run_gate(config) == ["money-convert-request:carol"]
        assert _requests(config) == {}
        assert set(_requests(config, "answered:")) == {"answered:carol:1"}

    def test_a_conversion_arriving_after_the_last_claim_is_queued_again(
        self, config, scripted, monkeypatch,
    ):
        first = _pending(config, _checking())
        convert_requests.queue_conversion(config, "alice", first)
        late = {}
        answer = convert_requests._record_answered

        def answer_after_an_upload(config_, user_id):
            late["id"] = _pending(config, _checking())
            convert_requests.queue_conversion(config, "alice", late["id"])
            answer(config_, user_id)

        monkeypatch.setattr(convert_requests, "_record_answered", answer_after_an_upload)
        scripted["completer"] = Scripted(layout_reply(sf.checking_layout()))
        _run_gate(config)
        assert _conversion(config, late["id"])["state"] == "pending"
        assert set(_requests(config)) == {f"request:alice:{late['id']}"}

    def test_one_run_per_user(self, config, scripted):
        convert_requests.queue_conversion(config, "alice", _pending(config, _checking()))
        convert_requests.queue_conversion(config, "alice", _pending(config, _checking()))
        convert_requests.queue_conversion(
            config, "bob", _pending(config, _checking(), user="bob"),
        )
        scripted["completer"] = Scripted(layout_reply(sf.checking_layout()))
        assert sorted(_run_gate(config)) == [
            "money-convert-request:alice", "money-convert-request:bob",
        ]

    def test_the_gate_spawns_nothing_when_idle(self, config):
        assert _run_gate(config) == []


class TestTheSchedulerGate:
    def test_a_live_run_for_the_user_is_not_doubled(self, config):
        from istota import scheduler

        convert_requests.queue_conversion(config, "alice", _pending(config, _checking()))
        release = threading.Event()
        holder = threading.Thread(target=release.wait, daemon=True)
        holder.start()
        inflight = {"money-convert-request:alice": holder}
        try:
            scheduler.poll_money_convert_requests(config, inflight)
            assert inflight["money-convert-request:alice"] is holder
        finally:
            release.set()
            holder.join(timeout=5)

    def test_the_gate_is_in_the_daemon_table(self, config):
        from istota import scheduler

        gates = scheduler.build_interval_gates(
            config, pool=None, background_checks={}, doctor_state={},
            pressure_state={}, backup_state={},
        )
        assert "money-convert-request" in {g.name for g in gates}


class TestTheAnswerSweep:
    def test_the_money_job_sweeps_answers_older_than_a_day(self, config):
        from istota.money import cli as money_cli

        old = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S")
        with db.get_db(config.db_path) as conn:
            for key, user in (("answered:alice:1", "alice"), ("answered:bob:1", "bob")):
                conn.execute(
                    "INSERT INTO shared_kv(namespace, key, value, written_by, updated_at)"
                    " VALUES (?, ?, ?, 'daemon', ?)",
                    (convert_requests.NAMESPACE, key, json.dumps({"user_id": user}), old),
                )
        ctx = SimpleNamespace(
            framework_config=config, active_user="alice", db_path=_db_path(config),
        )
        money_cli._sweep_import_staging(ctx)
        assert set(_requests(config, "answered:")) == {"answered:bob:1"}
