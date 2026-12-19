"""The `i18n_strings` store: what is due, backoff, and whose write wins
(i18n-catalog spec, Stage 2).

The translator job that drives these comes in Stage 3; here the store is
called directly, with synthetic templates standing in for the registry.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from istota import db
from istota.i18n import registry, store
from istota.i18n.registry import Template

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
SENT = Template(id="draft.ack.sent", english="Draft {id} was sent.", safety=True)
KEPT = Template(id="draft.ack.kept", english="Draft {id} is still waiting.")
POLISH_SENT = "Szkic {id} został wysłany."


@pytest.fixture
def templates(monkeypatch):
    monkeypatch.setattr(registry, "TEMPLATES", registry._check_registry([SENT, KEPT]))


@pytest.fixture
def conn(db_path, templates):
    with db.get_db(db_path) as connection:
        yield connection


def _ids(templates):
    return sorted(template.id for template in templates)


def _row(conn, template_id, language="pl"):
    return next(r for r in store.rows(conn, language) if r["template_id"] == template_id)


def _fail(conn, template=SENT, *, now=NOW, status="rejected", failure="placeholders"):
    return store.store_failure(conn, "pl", template, status=status, failure=failure,
                               model="general", now=now)


class TestDue:
    def test_every_template_is_due_with_no_rows(self, conn):
        assert _ids(store.due(conn, "pl", NOW)) == ["draft.ack.kept", "draft.ack.sent"]

    def test_an_ok_row_is_not_due(self, conn):
        store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        assert _ids(store.due(conn, "pl", NOW)) == ["draft.ack.kept"]

    def test_a_failure_waits_out_its_backoff(self, conn):
        _fail(conn)
        assert _row(conn, SENT.id)["attempts"] == 1
        assert SENT not in store.due(conn, "pl", NOW + timedelta(minutes=59))
        assert SENT in store.due(conn, "pl", NOW + timedelta(hours=1))

    def test_the_backoff_grows_then_stops_at_max_attempts(self, conn):
        _fail(conn)
        _fail(conn, now=NOW + timedelta(hours=1), status="failed", failure="no_answer")
        row = _row(conn, SENT.id)
        assert row["attempts"] == 2 and row["status"] == "failed"
        assert SENT not in store.due(conn, "pl", NOW + timedelta(hours=6, minutes=59))
        assert SENT in store.due(conn, "pl", NOW + timedelta(hours=7))
        _fail(conn, now=NOW + timedelta(hours=7))
        assert _row(conn, SENT.id)["attempts"] == store.MAX_ATTEMPTS
        assert SENT not in store.due(conn, "pl", NOW + timedelta(days=30))

    def test_a_row_past_max_attempts_is_due_again_once_the_english_changes(self, conn, monkeypatch):
        for hours in (0, 1, 7):
            _fail(conn, now=NOW + timedelta(hours=hours))
        edited = Template(id=SENT.id, english="Draft {id} has been sent.", safety=True)
        monkeypatch.setattr(registry, "TEMPLATES", registry._check_registry([edited, KEPT]))
        assert edited in store.due(conn, "pl", NOW + timedelta(hours=8))
        _fail(conn, edited, now=NOW + timedelta(hours=8))
        assert _row(conn, SENT.id)["attempts"] == 1

    def test_a_changed_note_makes_an_ok_row_due(self, conn, monkeypatch):
        store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        noted = Template(id=SENT.id, english=SENT.english, note="After a send.", safety=True)
        monkeypatch.setattr(registry, "TEMPLATES", registry._check_registry([noted, KEPT]))
        assert noted in store.due(conn, "pl", NOW)
        assert _row(conn, SENT.id)["stale"] is True
        assert store.current(conn, "pl") == {}

    def test_an_admin_row_is_never_due_while_current(self, conn):
        store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        assert store.reject(conn, "pl", SENT.id, "admin", now=NOW)
        assert SENT not in store.due(conn, "pl", NOW + timedelta(days=30))
        assert store.forget(conn, "pl", SENT.id)
        assert SENT in store.due(conn, "pl", NOW)


class TestWrites:
    def test_a_model_write_never_overwrites_a_current_admin_row(self, conn):
        store.store_ok(conn, "pl", SENT, "Szkic {id} wysłano.", origin="admin", model=None, by="admin", now=NOW)
        assert not store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        assert not _fail(conn)
        row = _row(conn, SENT.id)
        assert (row["text"], row["origin"], row["reviewed_by"]) == ("Szkic {id} wysłano.", "admin", "admin")

    def test_a_stale_admin_row_is_replaced_by_the_model(self, conn, monkeypatch):
        store.store_ok(conn, "pl", SENT, "Szkic {id} wysłano.", origin="admin", model=None, by="admin", now=NOW)
        edited = Template(id=SENT.id, english="Draft {id} has been sent.", safety=True)
        monkeypatch.setattr(registry, "TEMPLATES", registry._check_registry([edited, KEPT]))
        assert store.store_ok(conn, "pl", edited, POLISH_SENT, origin="model", model="general", now=NOW)
        assert _row(conn, SENT.id)["origin"] == "model"

    def test_nothing_is_written_when_the_english_changed_since_the_batch_began(self, conn, monkeypatch):
        edited = Template(id=SENT.id, english="Draft {id} has been sent.", safety=True)
        monkeypatch.setattr(registry, "TEMPLATES", registry._check_registry([edited, KEPT]))
        assert not store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        assert not _fail(conn, SENT)
        assert store.rows(conn, "pl") == []

    def test_a_text_failing_the_checks_is_refused(self, conn):
        with pytest.raises(ValueError, match="placeholders"):
            store.store_ok(conn, "pl", SENT, "Szkic został wysłany.", origin="admin", model=None, by="admin")
        assert store.rows(conn, "pl") == []

    def test_english_is_never_stored(self, conn):
        with pytest.raises(ValueError):
            store.store_ok(conn, "en", SENT, SENT.english, origin="admin", model=None, by="admin")

    def test_the_stored_text_is_stripped(self, conn):
        store.store_ok(conn, "pl", SENT, f"  {POLISH_SENT}\n", origin="model", model="general", now=NOW)
        assert store.current(conn, "pl") == {SENT.id: POLISH_SENT}

    def test_a_failed_retry_keeps_an_ok_translation(self, conn):
        store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        assert not _fail(conn)
        assert store.current(conn, "pl") == {SENT.id: POLISH_SENT}

    def test_success_clears_the_failure_and_the_count(self, conn):
        _fail(conn)
        store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        row = _row(conn, SENT.id)
        assert (row["status"], row["failure"], row["attempts"], row["next_attempt_at"]) == ("ok", None, 0, None)

    def test_unknown_codes_and_statuses_are_refused(self, conn):
        with pytest.raises(ValueError):
            _fail(conn, failure="nonsense")
        with pytest.raises(ValueError):
            _fail(conn, status="ok")

    def test_each_write_commits_on_its_own(self, conn, db_path):
        store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        assert not conn.in_transaction
        with db.get_db(db_path) as other:
            assert store.current(other, "pl") == {SENT.id: POLISH_SENT}


class TestAdminActions:
    def test_mark_reviewed_needs_an_ok_row(self, conn):
        assert not store.mark_reviewed(conn, "pl", SENT.id, "admin")
        store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        assert store.mark_reviewed(conn, "pl", SENT.id, "admin", now=NOW)
        assert _row(conn, SENT.id)["reviewed_by"] == "admin"

    def test_reject_falls_back_to_english(self, conn):
        store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        assert store.reject(conn, "pl", SENT.id, "admin", now=NOW)
        row = _row(conn, SENT.id)
        assert (row["status"], row["origin"], row["failure"], row["text"]) == (
            "rejected", "admin", "admin_rejected", None)
        assert store.current(conn, "pl") == {}

    def test_actions_on_a_missing_row_say_so(self, conn):
        assert not store.reject(conn, "pl", SENT.id, "admin")
        assert not store.reject(conn, "pl", "no.such.id", "admin")
        assert not store.forget(conn, "pl", SENT.id)


class TestHourlyCap:
    def test_model_attempts_are_counted_since_a_moment(self, conn):
        store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW)
        _fail(conn, KEPT, now=NOW + timedelta(minutes=30))
        store.store_ok(conn, "de", SENT, "Entwurf {id} wurde gesendet.", origin="model", model="general",
                       now=NOW - timedelta(hours=2))
        assert store.model_attempts_since(conn, NOW - timedelta(hours=1)) == 2
        assert store.model_attempts_since(conn, NOW + timedelta(minutes=1)) == 1

    def test_admin_rows_and_reviews_do_not_count(self, conn):
        store.store_ok(conn, "pl", SENT, POLISH_SENT, origin="model", model="general", now=NOW - timedelta(hours=2))
        store.mark_reviewed(conn, "pl", SENT.id, "admin", now=NOW)
        store.store_ok(conn, "pl", KEPT, "Szkic {id} wciąż czeka.", origin="admin", model=None, by="admin", now=NOW)
        assert store.model_attempts_since(conn, NOW - timedelta(hours=1)) == 0
