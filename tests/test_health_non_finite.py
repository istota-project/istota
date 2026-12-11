"""No NaN or infinity reaches the health database (ISSUE-1182).

`float()` accepts `nan`, `inf`, `Infinity` and `1e999`. A NaN is stored by
SQLite as NULL, so a `REAL NOT NULL` insert raised and the whole CSV import
answered 500; an infinity was stored, and every later response carrying the
row failed to render, the Labs page among them. Each parse of a value a person
or a model typed now refuses a non-finite number.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.health import db as health_db
from istota.health._migrate import ensure_initialised
from istota.health.routes import get_user_context, require_auth, router
from istota.health.workspace import synthesize_health_context
from tests.test_health_skill import _run

BASE = "/istota/api/health"


@pytest.fixture
def ctx(tmp_path: Path):
    c = synthesize_health_context("alice", tmp_path / "workspace")
    ensure_initialised(c)
    return c


@pytest.fixture
def client(ctx) -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix=BASE)
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_context] = lambda: ctx
    return TestClient(app)


def _import(client, csv: str):
    return client.post(BASE + "/csv/import", files={"file": ("labs.csv", csv.encode(), "text/csv")})


def test_a_nan_cell_is_skipped_with_a_warning_not_a_500(client):
    resp = _import(
        client,
        "Date,Lab,Glucose (mg/dL),Sodium (mmol/L)\n"
        "2026-03-01,Example Lab,92,NaN\n"
        "2026-04-01,Example Lab,95,140\n",
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["panels_created"] == 2
    assert any("Sodium" in w and "NaN" in w for w in body["warnings"]), body["warnings"]


@pytest.mark.parametrize("cell", ["inf", "-Infinity", "1e999"])
def test_an_infinite_cell_does_not_break_the_labs_page(client, cell):
    resp = _import(client, f"Date,Lab,Glucose (mg/dL),Sodium (mmol/L)\n2026-03-01,Example Lab,92,{cell}\n")
    assert resp.status_code == 200, resp.text
    assert resp.json()["biomarkers_created"] == 1
    assert client.get(BASE + "/labs/matrix").status_code == 200


@pytest.mark.parametrize("value", ['"Infinity"', '"nan"', "1e999", "NaN"])
def test_a_non_finite_stat_is_refused(client, value):
    resp = client.post(
        BASE + "/stats",
        content=f'{{"metric": "weight", "value": {value}, "unit": "kg"}}',
        headers={"content-type": "application/json"},
    )
    assert resp.status_code == 400, resp.text
    assert client.get(BASE + "/stats/latest").status_code == 200


@pytest.mark.parametrize("field", ["value", "ref_range_low", "ref_range_high"])
def test_a_non_finite_biomarker_number_is_refused(client, ctx, field):
    pid = client.post(BASE + "/panels", json={"drawn_at": "2026-05-08"}).json()["id"]
    marker = {"name": "Glucose", "value": 92, "unit": "mg/dL", field: "Infinity"}
    resp = client.post(f"{BASE}/panels/{pid}/biomarkers", json={"biomarkers": [marker], "confirm": True})
    assert resp.status_code == 400, resp.text
    assert client.get(f"{BASE}/panels/{pid}").status_code == 200


def test_a_non_numeric_biomarker_value_is_400_not_500(client):
    pid = client.post(BASE + "/panels", json={"drawn_at": "2026-05-08"}).json()["id"]
    marker = {"name": "Glucose", "value": "high", "unit": "mg/dL"}
    resp = client.post(f"{BASE}/panels/{pid}/biomarkers", json={"biomarkers": [marker]})
    assert resp.status_code == 400, resp.text


def test_an_infinite_height_setting_is_refused(client):
    resp = client.put(BASE + "/settings", json={"height_cm": "inf"})
    assert resp.status_code == 400, resp.text


@pytest.fixture
def ready(tmp_path):
    import os

    c = synthesize_health_context("alice", tmp_path / "workspace")
    ensure_initialised(c)
    env = {
        **os.environ,
        "HEALTH_DB_PATH": str(c.db_path),
        "ISTOTA_DEFERRED_DIR": "",
        "ISTOTA_TASK_ID": "",
        "NEXTCLOUD_MOUNT_PATH": str(tmp_path / "mount"),
        "ISTOTA_USER_ID": "alice",
    }
    return c, env


@pytest.mark.parametrize("args", [
    ["log", "weight", "inf"],
    ["log", "weight", "nan", "--unit", "lb"],
    ["set", "height", "inf"],
])
def test_the_skill_refuses_a_non_finite_value(ready, args):
    c, env = ready
    out = _run(args, env, expect_success=False)
    assert out.get("status") == "error", out
    with health_db.connect(c.db_path) as conn:
        assert health_db.latest_stats(conn) == {}
        assert "height_cm" not in health_db.get_settings(conn)


@pytest.mark.parametrize("args", [
    ["set", "height", "1e308in"],
    ["set", "height", '1e308"'],
    ["log", "body_temp", "1.7e308", "--unit", "F"],
])
def test_a_conversion_that_overflows_is_refused(ready, args):
    c, env = ready
    out = _run(args, env, expect_success=False)
    assert out.get("status") == "error", out
    with health_db.connect(c.db_path) as conn:
        assert health_db.latest_stats(conn) == {}
        assert "height_cm" not in health_db.get_settings(conn)


@pytest.mark.parametrize("extra", [["nan"], ["92", "--ref-low=-inf"]])
def test_the_skill_refuses_a_non_finite_biomarker(ready, extra):
    c, env = ready
    pid = _run(["add-panel", "--drawn-at", "2026-05-08"], env)["id"]
    value, *flags = extra
    out = _run(["add-biomarker", str(pid), "Glucose", value, "mg/dL", *flags], env, expect_success=False)
    assert out.get("status") == "error", out
    with health_db.connect(c.db_path) as conn:
        assert health_db.list_biomarkers_for_panel(conn, pid) == []


def test_the_deferred_replay_skips_a_non_finite_value(ctx, tmp_path):
    import json
    from unittest.mock import MagicMock

    from istota import health as health_pkg
    from istota import scheduler_deferred

    user_temp = tmp_path / "user_temp"
    user_temp.mkdir()
    (user_temp / "task_7_health_ops.json").write_text(json.dumps([
        {"op": "insert_stat", "metric": "weight", "value": float("inf"), "unit": "kg"},
        {"op": "insert_panel", "drawn_at": "2026-05-08", "ref": "p"},
        {"op": "insert_biomarker", "panel_ref": "p", "name": "Glucose", "value": float("inf"), "unit": "mg/dL"},
        {"op": "insert_biomarker", "panel_ref": "p", "name": "Sodium", "value": 140, "unit": "mmol/L",
         "ref_range_high": float("inf")},
        {"op": "set_setting", "key": "height_cm", "value": 1e999},
        {"op": "insert_stat", "metric": "weight", "value": 80, "unit": "kg"},
    ]))
    original = health_pkg.resolve_for_user
    health_pkg.resolve_for_user = MagicMock(return_value=ctx)
    try:
        scheduler_deferred._process_deferred_health_ops(
            MagicMock(), MagicMock(id=7, user_id="alice"), user_temp,
        )
    finally:
        health_pkg.resolve_for_user = original
    with health_db.connect(ctx.db_path) as conn:
        assert [s.value for s in health_db.list_stats(conn)] == [80.0]
        panel = health_db.list_panels(conn, include_drafts=True)[0]
        assert health_db.list_biomarkers_for_panel(conn, panel.id) == []
        assert "height_cm" not in health_db.get_settings(conn)
