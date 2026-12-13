"""The per-user wake-up requests the money daemon hand-offs keep in `shared_kv`.

The framework database is real; the namespace is an invented one, so these
read the helpers apart from either caller.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from istota import db
from istota.config import Config
from istota.money import kv_requests

NS = "_money_test"


@pytest.fixture
def config(tmp_path):
    cfg = Config(db_path=tmp_path / "istota.db")
    db.init_db(cfg.db_path)
    return cfg


def _rows(config, namespace=NS):
    with db.get_db(config.db_path) as conn:
        return {r["key"]: json.loads(r["value"]) for r in conn.execute(
            "SELECT key, value FROM shared_kv WHERE namespace = ?", (namespace,),
        )}


def _queue(config, user, item, *, max_pending=3, namespace=NS):
    return kv_requests.queue_request(
        config, namespace, user, item, {"thing_id": item}, max_pending=max_pending,
    )


class TestQueue:
    def test_a_request_names_its_user_and_item(self, config):
        key = _queue(config, "alice", 7)
        assert key == "request:alice:7"
        row = _rows(config)[key]
        assert list(row) == ["user_id", "thing_id", "at"]
        assert row["user_id"] == "alice" and row["thing_id"] == 7

    def test_the_limit_counts_one_users_requests(self, config):
        for item in (1, 2):
            assert _queue(config, "alice", item, max_pending=2)
        assert _queue(config, "bob", 1, max_pending=2) == "request:bob:1"
        assert _queue(config, "alice", 3, max_pending=2) is None
        assert set(_rows(config)) == {"request:alice:1", "request:alice:2", "request:bob:1"}

    def test_a_held_key_is_rewritten_past_the_limit(self, config):
        _queue(config, "alice", 1, max_pending=1)
        assert _queue(config, "alice", 1, max_pending=1) == "request:alice:1"

    def test_namespaces_do_not_share_a_limit(self, config):
        _queue(config, "alice", 1, max_pending=1)
        assert _queue(config, "alice", 2, max_pending=1, namespace="_money_other")


class TestPendingUsers:
    def test_users_with_a_request_sorted(self, config):
        _queue(config, "bob", 1)
        _queue(config, "alice", 1)
        _queue(config, "alice", 2)
        _queue(config, "carol", 1, namespace="_money_other")
        assert kv_requests.pending_users(config, NS, log_prefix="money_test") == ["alice", "bob"]

    def test_a_request_naming_no_user_is_dropped(self, config, caplog):
        with db.get_db(config.db_path) as conn:
            db.shared_kv_set(conn, NS, "request:x:1", "not json", "money")
            db.shared_kv_set(conn, NS, "request:y:1", json.dumps({"user_id": ""}), "money")
        _queue(config, "alice", 1)
        with caplog.at_level(logging.WARNING, logger="istota.money.kv_requests"):
            users = kv_requests.pending_users(config, NS, log_prefix="money_test")
        assert users == ["alice"]
        assert set(_rows(config)) == {"request:alice:1"}
        assert "money_test_request_dropped key=request:x:1" in caplog.text

    def test_no_database_no_users(self, tmp_path):
        cfg = Config(db_path=tmp_path / "missing.db")
        assert kv_requests.pending_users(cfg, NS, log_prefix="money_test") == []
        assert not cfg.db_path.exists()


class TestAnswered:
    def test_every_request_of_the_user_moves_to_answered(self, config):
        _queue(config, "alice", 1)
        _queue(config, "alice", 2)
        _queue(config, "bob", 1)
        kv_requests.record_answered(config, NS, "alice", log_prefix="money_test")
        rows = _rows(config)
        assert set(rows) == {"answered:alice:1", "answered:alice:2", "request:bob:1"}
        assert rows["answered:alice:1"]["thing_id"] == 1
        assert "answered_at" in rows["answered:alice:1"]

    def test_a_failed_write_is_logged_not_raised(self, config, monkeypatch, caplog):
        _queue(config, "alice", 1)

        def _boom(*a, **kw):
            raise RuntimeError("disk")

        monkeypatch.setattr(db, "shared_kv_set", _boom)
        with caplog.at_level(logging.WARNING, logger="istota.money.kv_requests"):
            kv_requests.record_answered(config, NS, "alice", log_prefix="money_test")
        assert "money_test_answer_unwritten user=alice" in caplog.text
        assert set(_rows(config)) == {"request:alice:1"}


class TestSweep:
    def test_old_answers_of_the_user_go(self, config):
        now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        old = (now - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S")
        fresh = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        with db.get_db(config.db_path) as conn:
            for namespace, key, user, at in (
                (NS, "answered:alice:1", "alice", old),
                (NS, "answered:alice:2", "alice", fresh),
                (NS, "answered:bob:1", "bob", old),
                (NS, "request:alice:3", "alice", old),
                ("_money_other", "answered:alice:1", "alice", old),
            ):
                conn.execute(
                    "INSERT INTO shared_kv(namespace, key, value, written_by, updated_at)"
                    " VALUES (?, ?, ?, 'daemon', ?)",
                    (namespace, key, json.dumps({"user_id": user}), at),
                )
        assert kv_requests.sweep_answered(config, NS, "alice", now=now) == 1
        assert set(_rows(config)) == {"answered:alice:2", "answered:bob:1", "request:alice:3"}
        assert set(_rows(config, "_money_other")) == {"answered:alice:1"}

    def test_max_age_is_the_callers(self, config):
        _queue(config, "alice", 1)
        kv_requests.record_answered(config, NS, "alice", log_prefix="money_test")
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        assert kv_requests.sweep_answered(
            config, NS, "alice", now=later, max_age=timedelta(hours=1)) == 1

    def test_no_database_sweeps_nothing(self, tmp_path):
        cfg = Config(db_path=tmp_path / "missing.db")
        assert kv_requests.sweep_answered(cfg, NS, "alice") == 0
