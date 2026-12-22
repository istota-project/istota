"""``istota-skill health delete-stat`` (ISSUE-1400): a mistyped measurement
could be removed through no verb, so the bot kept reading it."""

import json
from pathlib import Path

import pytest

from istota.health import db as health_db
from istota.health._migrate import ensure_initialised
from istota.health.workspace import synthesize_health_context
from tests.test_health_medication_skill import _replay, _run


def _db(tmp_path, user: str) -> Path:
    ctx = synthesize_health_context(user, tmp_path / user)
    ensure_initialised(ctx)
    return ctx.db_path


def _env(db_path: Path, deferred: Path | None = None) -> dict:
    return {
        "HEALTH_DB_PATH": str(db_path),
        "ISTOTA_USER_ID": "alice",
        "ISTOTA_DEFERRED_DIR": str(deferred) if deferred else "",
        "ISTOTA_TASK_ID": "99" if deferred else "",
    }


def _add(db_path: Path, value: float, *, metric="weight", unit="kg", **kwargs) -> int:
    with health_db.connect(db_path) as conn:
        sid = health_db.insert_stat(conn, metric=metric, value=value, unit=unit, **kwargs)
        conn.commit()
    return sid


def _values(db_path: Path) -> list[float]:
    with health_db.connect(db_path) as conn:
        return sorted(s.value for s in health_db.list_stats(conn))


@pytest.fixture
def alice(tmp_path) -> Path:
    return _db(tmp_path, "alice")


def test_it_removes_the_row_and_says_which(alice):
    _add(alice, 82.5)
    wrong = _add(alice, 825)
    env = _env(alice)
    assert _run(["latest"], env)["stats"]["weight"]["id"] == wrong

    out = _run(["delete-stat", str(wrong)], env)

    assert out["status"] == "ok"
    assert (out["deleted"]["id"], out["deleted"]["value"]) == (wrong, 825)
    assert "note" not in out
    assert _values(alice) == [82.5]
    assert _run(["latest"], env)["stats"]["weight"]["value"] == 82.5


@pytest.mark.parametrize("deferring", [False, True])
def test_an_id_the_user_does_not_have_is_refused(tmp_path, alice, deferring):
    """Each user's measurements are in their own database, so another user's id
    is one this user does not have."""
    bob = _db(tmp_path, "bob")
    _add(bob, 70)
    theirs = _add(bob, 71)
    _add(alice, 82.5)
    ddir = tmp_path / "deferred"
    ddir.mkdir()

    out = _run(["delete-stat", str(theirs)], _env(alice, ddir if deferring else None),
               expect_success=False)

    assert f"measurement {theirs} not found" in out["error"]
    assert _values(alice) == [82.5]
    assert _values(bob) == [70, 71]
    assert not list(ddir.iterdir())


@pytest.mark.parametrize("source, says", [
    ("garmin", "Garmin sync"), ("lab_panel", "lab panel"),
])
def test_a_row_that_can_come_back_says_so(alice, source, says):
    sid = _add(alice, 60, metric="resting_hr", unit="bpm", source=source, source_ref=1)
    assert says in _run(["delete-stat", str(sid)], _env(alice))["note"]


def test_the_deferred_op_removes_it_after_the_task(tmp_path, alice):
    _add(alice, 82.5)
    wrong = _add(alice, 825)
    ddir = tmp_path / "deferred"
    ddir.mkdir()

    out = _run(["delete-stat", str(wrong)], _env(alice, ddir))
    assert out["deferred"] is True
    assert _values(alice) == [82.5, 825]

    ops = json.loads((ddir / "task_99_health_ops.json").read_text())
    assert ops == [{"op": "delete_stat", "stat_id": wrong}]
    assert _replay(alice, ddir, ops) == 1
    assert _values(alice) == [82.5]


def test_a_corrected_old_measurement_does_not_become_the_latest(alice):
    """Correcting is delete, then log with the old date, so the corrected row
    has the highest id and not the newest reading."""
    env = _env(alice)
    wrong = _add(alice, 825, measured_at="2026-01-05T09:00:00Z")
    _add(alice, 80, measured_at="2026-12-20T09:00:00Z")
    _run(["delete-stat", str(wrong)], env)
    _run(["log", "weight", "82.5", "--date", "2026-01-05T09:00:00Z"], env)
    assert _run(["latest"], env)["stats"]["weight"]["value"] == 80
