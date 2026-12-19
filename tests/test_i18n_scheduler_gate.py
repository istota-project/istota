"""The `i18n-translate` gate (i18n-catalog spec, Stage 3).

The job holds a model call for up to `[i18n] timeout_seconds`, so the gate is
background, and a language chosen in Settings is picked up on the next tick.
"""

from __future__ import annotations

from istota.config import Config, I18nConfig
from istota.i18n import translate
from istota.scheduler import build_interval_gates


def _gate(config: Config):
    return {g.name: g for g in build_interval_gates(config)}["i18n-translate"]


def test_the_gate_is_in_the_table_after_the_phone_room_backfill():
    names = [g.name for g in build_interval_gates(Config())]
    assert names.index("i18n-translate") == names.index("phone-room-backfill") + 1


def test_it_runs_every_minute_in_the_background():
    gate = _gate(Config())
    assert gate.interval(Config()) == 60
    assert gate.background
    assert gate.overlap_expected, "a first pass outlives a tick; that is not a warning"
    assert not gate.one_shot
    assert gate.on_error


def test_it_is_off_when_the_catalog_is_disabled():
    gate = _gate(Config())
    assert gate.enabled(Config()) is True
    assert gate.enabled(Config(i18n=I18nConfig(enabled=False))) is False


def test_it_runs_the_translator_with_the_daemons_config(monkeypatch):
    seen = []
    monkeypatch.setattr(translate, "run_due", lambda config: seen.append(config))
    config = Config()
    _gate(config).run(0.0)
    assert seen == [config]
