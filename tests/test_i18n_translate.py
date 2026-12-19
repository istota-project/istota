"""The translator job (i18n-catalog spec, Stage 3).

A fake stands in for `executor.build_narrow_completer`, as in
`tests/test_reply_offers.py`, and answers by the completer's label: the batch
translation, the back-translation of a safety string, and the judge. Synthetic
templates stand in for the registry, which holds no surface templates yet; rows
land in a real framework database through `store`.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from istota import db
from istota.config import Config, I18nConfig
from istota.i18n import registry, store, translate
from istota.i18n.registry import Template

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

SENT = Template(id="draft.ack.sent", english="Draft {id} was sent.",
                note="After the user approved a held email.")
NOTHING = Template(id="draft.ack.nothing", english="Nothing is waiting for your answer.")
DISCARDED = Template(id="draft.ack.discarded", english="Draft {id} was discarded. Nothing was sent.",
                     safety=True, protected=("Nothing",))

POLISH = {
    SENT.id: "Szkic {id} został wysłany.",
    NOTHING.id: "Nic nie czeka na Twoją odpowiedź.",
    DISCARDED.id: "Szkic {id} został odrzucony. Nothing nie zostało wysłane.",
}
BACK = {
    POLISH[DISCARDED.id]: "Draft {id} was rejected. Nothing was sent.",
}


@pytest.fixture
def templates(monkeypatch):
    monkeypatch.setattr(registry, "TEMPLATES", registry._check_registry([SENT, NOTHING, DISCARDED]))


@pytest.fixture
def config(db_path):
    return Config(db_path=db_path, i18n=I18nConfig(languages=["en", "pl", "de"]))


def _set_language(config, user_id, language):
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "INSERT INTO user_profiles (user_id, language) VALUES (?, ?)"
            " ON CONFLICT (user_id) DO UPDATE SET language = excluded.language",
            (user_id, language),
        )


def _rows(config, language="pl"):
    with db.get_db(config.db_path) as conn:
        return {row["template_id"]: row for row in store.rows(conn, language)}


def _current(config, language="pl"):
    with db.get_db(config.db_path) as conn:
        return store.current(conn, language)


def _quoted(text):
    return json.dumps(text, ensure_ascii=False)


class _Fake:
    """Stands in for `executor.build_narrow_completer`, answering by label."""

    def __init__(self, *, translations=None, back=None, judge="same", raw=None, raises=None,
                 during=None):
        self.translations = dict(POLISH if translations is None else translations)
        self.back = dict(BACK if back is None else back)
        self.judge = judge
        self.raw = raw
        self.raises = raises
        self.during = during
        self.builds: list[dict] = []
        self.prompts: list[tuple[str, str]] = []

    def __call__(self, config, **kwargs):
        self.builds.append(kwargs)
        label = kwargs["label"]

        def completer(prompt):
            self.prompts.append((label, prompt))
            if self.during is not None:
                self.during(label, prompt)
            if self.raises is not None:
                raise self.raises
            if label == translate.TRANSLATE_LABEL:
                if self.raw is not None:
                    return self.raw
                asked = [t for t in registry.TEMPLATES.values() if f'"{t.id}"' in prompt]
                return json.dumps({t.id: self.translations[t.id]
                                   for t in asked if t.id in self.translations})
            if label == translate.BACK_LABEL:
                for candidate, english in self.back.items():
                    if _quoted(candidate) in prompt:
                        return json.dumps({"english": english})
                return "no idea"
            assert label == translate.JUDGE_LABEL
            return json.dumps({"answer": self.judge})

        return completer

    def translate_prompts(self):
        return [p for label, p in self.prompts if label == translate.TRANSLATE_LABEL]


@pytest.fixture
def fake(monkeypatch):
    def install(**kwargs):
        stub = _Fake(**kwargs)
        monkeypatch.setattr("istota.executor.build_narrow_completer", stub)
        return stub
    return install


def _run(config, now=NOW):
    return translate.run_due(config, now=now)


class TestAFullBatch:
    def test_every_answer_is_stored(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        stub = fake()
        report = _run(config)
        assert _current(config) == POLISH
        assert report.languages["pl"].stored == 3
        assert len(stub.translate_prompts()) == 1

    def test_the_calls_are_narrow_billed_to_a_user_of_the_language(self, templates, config, fake):
        _set_language(config, "zoe", "pl")
        _set_language(config, "bob", "PL")
        _set_language(config, "carol", "")
        stub = fake()
        _run(config)
        translate_build = stub.builds[0]
        assert translate_build["user_id"] == "bob"
        assert translate_build["source_type"] == "i18n"
        assert translate_build["origin"] == "i18n"
        assert translate_build["model"] == config.i18n.model
        assert translate_build["timeout"] == config.i18n.timeout_seconds
        judge = [b for b in stub.builds if b["label"] == translate.JUDGE_LABEL]
        assert judge and judge[0]["model"] == config.i18n.check_model

    def test_the_prompt_carries_the_templates_and_the_language(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        stub = fake()
        _run(config)
        prompt = stub.translate_prompts()[0]
        assert "Polish" in prompt and "polski" in prompt
        assert SENT.english in prompt and SENT.note in prompt
        assert _quoted(DISCARDED.protected[0]) in prompt

    def test_a_model_row_names_its_model(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        fake()
        _run(config)
        row = _rows(config)[SENT.id]
        assert row["origin"] == "model"
        assert row["model"]

    def test_batches_follow_the_batch_size(self, templates, config, fake):
        config.i18n.batch_size = 2
        _set_language(config, "alice", "pl")
        stub = fake()
        _run(config)
        assert len(stub.translate_prompts()) == 2
        assert _current(config) == POLISH

    def test_each_language_in_use_is_translated(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        _set_language(config, "bert", "de")
        stub = fake()
        _run(config)
        assert len(stub.translate_prompts()) == 2
        assert _current(config, "de") == POLISH


class TestNothingToDo:
    def test_disabled_makes_no_call(self, templates, config, fake):
        config.i18n.enabled = False
        _set_language(config, "alice", "pl")
        stub = fake()
        assert _run(config).languages == {}
        assert stub.builds == []

    def test_english_users_make_no_call(self, templates, config, fake):
        _set_language(config, "alice", "en")
        _set_language(config, "bob", "")
        stub = fake()
        _run(config)
        assert stub.builds == []

    def test_an_unlisted_language_is_not_translated(self, templates, config, fake):
        _set_language(config, "alice", "fi")
        stub = fake()
        _run(config)
        assert stub.builds == []

    def test_a_translated_catalog_is_not_asked_again(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        fake()
        _run(config)
        stub = fake()
        _run(config, NOW + timedelta(minutes=1))
        assert stub.builds == []

    def test_no_database_is_an_empty_report(self, templates, tmp_path, fake):
        stub = fake()
        config = Config(db_path=tmp_path / "absent.db", i18n=I18nConfig(languages=["pl"]))
        assert _run(config).languages == {}
        assert stub.builds == []
        assert not (tmp_path / "absent.db").exists()


class TestFailures:
    def test_no_json_fails_the_batch_with_backoff(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        fake(raw="I would rather not.")
        report = _run(config)
        rows = _rows(config)
        assert {r["status"] for r in rows.values()} == {"failed"}
        assert {r["failure"] for r in rows.values()} == {"no_answer"}
        assert {r["attempts"] for r in rows.values()} == {1}
        assert report.languages["pl"].failed == 3
        stub = fake()
        _run(config, NOW + timedelta(minutes=30))
        assert stub.builds == []
        _run(config, NOW + timedelta(hours=1, minutes=1))
        assert _current(config) == POLISH

    def test_a_raising_completer_fails_the_batch(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        fake(raises=TimeoutError("slow"))
        _run(config)
        assert {r["failure"] for r in _rows(config).values()} == {"no_answer"}

    def test_a_json_array_is_no_answer(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        fake(raw='["Szkic"]')
        _run(config)
        assert {r["failure"] for r in _rows(config).values()} == {"no_answer"}

    def test_one_bad_placeholder_rejects_that_one(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        fake(translations={**POLISH, SENT.id: "Szkic {numer} został wysłany."})
        report = _run(config)
        rows = _rows(config)
        assert (rows[SENT.id]["status"], rows[SENT.id]["failure"]) == ("rejected", "placeholders")
        assert set(_current(config)) == {NOTHING.id, DISCARDED.id}
        assert report.languages["pl"].rejected == 1
        assert report.languages["pl"].stored == 2

    def test_a_missing_id_fails_that_one(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        fake(translations={k: v for k, v in POLISH.items() if k != NOTHING.id})
        _run(config)
        rows = _rows(config)
        assert (rows[NOTHING.id]["status"], rows[NOTHING.id]["failure"]) == ("failed", "missing")
        assert set(_current(config)) == {SENT.id, DISCARDED.id}

    def test_an_id_not_in_the_batch_is_ignored(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        fake(translations={**POLISH, "draft.ack.other": "Inne."})
        _run(config)
        assert "draft.ack.other" not in _rows(config)

    def test_a_safety_string_the_judge_calls_different_is_rejected(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        stub = fake(judge="different")
        _run(config)
        rows = _rows(config)
        assert (rows[DISCARDED.id]["status"], rows[DISCARDED.id]["failure"]) == ("rejected", "back_check")
        assert set(_current(config)) == {SENT.id, NOTHING.id}
        judge_prompt = [p for label, p in stub.prompts if label == translate.JUDGE_LABEL][0]
        assert _quoted(DISCARDED.english) in judge_prompt
        assert _quoted(BACK[POLISH[DISCARDED.id]]) in judge_prompt

    def test_only_safety_strings_are_back_checked(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        stub = fake()
        _run(config)
        back = [p for label, p in stub.prompts if label == translate.BACK_LABEL]
        assert len(back) == 1
        assert _quoted(POLISH[DISCARDED.id]) in back[0]

    def test_an_unparsed_back_translation_is_rejected(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        fake(back={})
        _run(config)
        assert _rows(config)[DISCARDED.id]["failure"] == "back_check"

    def test_an_unparsed_judge_is_rejected(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        fake(judge="probably")
        _run(config)
        assert _rows(config)[DISCARDED.id]["failure"] == "back_check"

    def test_no_log_line_carries_a_translation(self, templates, config, fake, caplog):
        _set_language(config, "alice", "pl")
        bad = "Szkic {numer} został wysłany."
        fake(translations={**POLISH, SENT.id: bad}, judge="different")
        with caplog.at_level(logging.DEBUG, logger="istota"):
            _run(config)
        assert "placeholders" in caplog.text
        for text in (bad, *POLISH.values(), *BACK.values()):
            assert text not in caplog.text


class TestTheHourlyCap:
    def test_the_cap_stops_the_batch(self, templates, config, fake):
        config.i18n.max_strings_per_hour = 2
        _set_language(config, "alice", "pl")
        stub = fake()
        report = _run(config)
        assert len(_current(config)) == 2
        assert report.languages["pl"].skipped == 1
        asked = [t for t in registry.TEMPLATES.values() if f'"{t.id}"' in stub.translate_prompts()[0]]
        assert len(asked) == 2

    def test_the_cap_counts_the_last_hour(self, templates, config, fake):
        config.i18n.max_strings_per_hour = 2
        _set_language(config, "alice", "pl")
        fake()
        _run(config)
        stub = fake()
        _run(config, NOW + timedelta(minutes=10))
        assert stub.builds == []
        _run(config, NOW + timedelta(hours=1, minutes=1))
        assert _current(config) == POLISH

    def test_zero_stops_new_translation(self, templates, config, fake):
        config.i18n.max_strings_per_hour = 0
        _set_language(config, "alice", "pl")
        stub = fake()
        report = _run(config)
        assert stub.builds == []
        assert report.languages["pl"].skipped == 3


class TestConcurrentWriters:
    def test_an_admin_row_written_during_the_call_wins(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        admin_text = "Szkic {id} poszedł."

        def admin_edits(label, prompt):
            if label == translate.TRANSLATE_LABEL:
                with db.get_db(config.db_path) as conn:
                    store.store_ok(conn, "pl", SENT, admin_text, origin="admin", model=None, by="root")

        fake(during=admin_edits)
        _run(config)
        row = _rows(config)[SENT.id]
        assert (row["origin"], row["text"]) == ("admin", admin_text)

    def test_english_changed_mid_batch_writes_nothing(self, templates, config, fake, monkeypatch):
        _set_language(config, "alice", "pl")
        edited = Template(id=SENT.id, english="Draft {id} went out.")

        def release(label, prompt):
            monkeypatch.setattr(registry, "TEMPLATES",
                                registry._check_registry([edited, NOTHING, DISCARDED]))

        fake(during=release)
        _run(config)
        assert SENT.id not in _rows(config)
        assert set(_current(config)) == {NOTHING.id, DISCARDED.id}

    def test_no_write_transaction_is_open_during_a_call(self, templates, config, fake):
        _set_language(config, "alice", "pl")
        seen: list[str] = []

        def try_to_write(label, prompt):
            other = sqlite3.connect(config.db_path, timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
            finally:
                other.close()
            seen.append(label)

        fake(during=try_to_write, judge="same")
        _run(config)
        assert set(seen) == {translate.TRANSLATE_LABEL, translate.BACK_LABEL, translate.JUDGE_LABEL}


class TestNeverRaises:
    def test_a_build_failure_is_a_failed_batch(self, templates, config, monkeypatch):
        _set_language(config, "alice", "pl")

        def broken(config, **kwargs):
            raise RuntimeError("no provider")

        monkeypatch.setattr("istota.executor.build_narrow_completer", broken)
        report = _run(config)
        assert report.languages["pl"].failed == 3

    def test_an_unexpected_error_is_a_warning(self, templates, config, monkeypatch, caplog):
        _set_language(config, "alice", "pl")
        monkeypatch.setattr(store, "due", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("x")))
        with caplog.at_level(logging.WARNING, logger="istota"):
            report = _run(config)
        assert report.languages.get("pl") is None or report.languages["pl"].stored == 0
        assert "OperationalError" in caplog.text
