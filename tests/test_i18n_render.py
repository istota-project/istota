"""Rendering a template in a user's language (i18n-catalog spec, Stage 2).

Synthetic templates stand in for the registry, which holds no surface
templates yet; rows are written through `store` into a real framework database.
"""

from __future__ import annotations

import logging
import sqlite3

import pytest

from istota import db
from istota.i18n import registry, render, store
from istota.i18n.registry import Template

DISCARDED = Template(id="draft.ack.discarded", english="Draft {id} to {recipients} was discarded.")
SENT = Template(id="draft.ack.sent", english="Draft {id} was sent.")
POLISH_DISCARDED = "Szkic {id} do {recipients} został odrzucony."


@pytest.fixture
def templates(monkeypatch):
    monkeypatch.setattr(registry, "TEMPLATES", registry._check_registry([DISCARDED, SENT]))


def _store_ok(db_path, template, text, language="pl"):
    with db.get_db(db_path) as conn:
        store.store_ok(conn, language, template, text, origin="model", model="general")


def _render(db_path, language, template_id, **values):
    with db.get_db(db_path) as conn:
        return render.render(conn, language, template_id, **values)


class TestEnglish:
    def test_english_needs_no_connection(self, templates):
        assert render.render(None, "en", "draft.ack.discarded", id=7, recipients="bob@example.com") == (
            "Draft 7 to bob@example.com was discarded.")

    def test_english_strings_need_no_connection(self, templates):
        assert render.strings_for(None, "en", ["draft.ack.sent"]) == {"draft.ack.sent": "Draft {id} was sent."}

    def test_a_language_with_no_rows_is_english(self, templates, db_path):
        assert _render(db_path, "pl", "draft.ack.sent", id=7) == "Draft 7 was sent."


class TestStoredTranslations:
    def test_an_ok_row_is_used(self, templates, db_path):
        _store_ok(db_path, DISCARDED, POLISH_DISCARDED)
        assert _render(db_path, "pl", "draft.ack.discarded", id=7, recipients="bob@example.com") == (
            "Szkic 7 do bob@example.com został odrzucony.")

    def test_another_languages_row_is_not(self, templates, db_path):
        _store_ok(db_path, DISCARDED, POLISH_DISCARDED)
        assert _render(db_path, "de", "draft.ack.discarded", id=7, recipients="x") == "Draft 7 to x was discarded."

    def test_a_row_made_from_older_english_is_ignored(self, templates, db_path, monkeypatch):
        _store_ok(db_path, DISCARDED, POLISH_DISCARDED)
        edited = Template(id=DISCARDED.id, english="Draft {id} to {recipients} has been discarded.")
        monkeypatch.setattr(registry, "TEMPLATES", registry._check_registry([edited, SENT]))
        assert _render(db_path, "pl", "draft.ack.discarded", id=7, recipients="x") == (
            "Draft 7 to x has been discarded.")

    def test_a_rejected_row_is_ignored(self, templates, db_path):
        _store_ok(db_path, DISCARDED, POLISH_DISCARDED)
        with db.get_db(db_path) as conn:
            assert store.reject(conn, "pl", DISCARDED.id, "admin")
        assert _render(db_path, "pl", "draft.ack.discarded", id=7, recipients="x") == "Draft 7 to x was discarded."

    def test_strings_for_mixes_translated_and_english_unformatted(self, templates, db_path):
        _store_ok(db_path, DISCARDED, POLISH_DISCARDED)
        with db.get_db(db_path) as conn:
            strings = render.strings_for(conn, "pl", [DISCARDED.id, SENT.id])
        assert strings == {DISCARDED.id: POLISH_DISCARDED, SENT.id: SENT.english}

    def test_rendering_inside_a_write_transaction_writes_nothing(self, templates, db_path):
        _store_ok(db_path, DISCARDED, POLISH_DISCARDED)
        with db.get_db(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            before = conn.total_changes
            text = render.render(conn, "pl", DISCARDED.id, id=1, recipients="x")
            assert conn.total_changes == before and conn.in_transaction
            conn.rollback()
        assert text == "Szkic 1 do x został odrzucony."


class TestTheCache:
    def test_a_new_row_is_seen_once_updated_at_moves(self, templates, db_path):
        with db.get_db(db_path) as conn:
            assert render.render(conn, "pl", SENT.id, id=3) == "Draft 3 was sent."
            _store_ok(db_path, SENT, "Szkic {id} został wysłany.")
            assert render.render(conn, "pl", SENT.id, id=3) == "Szkic 3 został wysłany."

    def test_a_deleted_row_is_seen(self, templates, db_path):
        _store_ok(db_path, SENT, "Szkic {id} został wysłany.")
        _store_ok(db_path, DISCARDED, POLISH_DISCARDED)
        with db.get_db(db_path) as conn:
            assert render.render(conn, "pl", DISCARDED.id, id=3, recipients="x").startswith("Szkic")
            # The newest row stays, so MAX(updated_at) does not move; the count does.
            store.forget(conn, "pl", SENT.id)
            assert render.render(conn, "pl", SENT.id, id=3) == "Draft 3 was sent."

    def test_an_unchanged_table_is_not_read_again(self, templates, db_path, monkeypatch):
        _store_ok(db_path, SENT, "Szkic {id} został wysłany.")
        reads = []
        real = store.current
        monkeypatch.setattr(store, "current", lambda conn, language: reads.append(language) or real(conn, language))
        for _ in range(3):
            assert _render(db_path, "pl", SENT.id, id=1) == "Szkic 1 został wysłany."
        assert reads == ["pl"]


class TestDatabaseErrors:
    def test_a_read_error_renders_english_and_logs_the_type(self, templates, tmp_path, caplog):
        bare = tmp_path / "bare.db"
        conn = sqlite3.connect(bare)  # no schema: i18n_strings does not exist
        try:
            with caplog.at_level(logging.WARNING, logger="istota.i18n"):
                text = render.render(conn, "pl", SENT.id, id=4)
        finally:
            conn.close()
        assert text == "Draft 4 was sent."
        assert "OperationalError" in caplog.text
        assert "no such table" not in caplog.text

    def test_a_closed_connection_renders_english(self, templates, db_path):
        with db.get_db(db_path) as conn:
            pass
        assert render.strings_for(conn, "pl", [SENT.id]) == {SENT.id: SENT.english}


class TestSafeFormat:
    def test_a_value_holding_a_placeholder_is_not_substituted_again(self, templates):
        text = render.render(None, "en", DISCARDED.id, id="{recipients}", recipients="{link}")
        assert text == "Draft {recipients} to {link} was discarded."

    def test_a_value_with_format_syntax_is_inserted_verbatim(self):
        assert render.safe_format("Subject: {subject}", {"subject": "{0.__class__} {x:>9} }{"}) == (
            "Subject: {0.__class__} {x:>9} }{")

    def test_a_missing_value_is_a_key_error(self, templates):
        with pytest.raises(KeyError):
            render.render(None, "en", DISCARDED.id, id=7)

    def test_an_extra_value_is_ignored(self, templates):
        assert render.render(None, "en", SENT.id, id=7, unused="x") == "Draft 7 was sent."

    def test_an_unknown_template_is_a_key_error(self, templates):
        with pytest.raises(KeyError):
            render.render(None, "en", "draft.ack.nothing")
