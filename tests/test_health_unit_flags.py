"""A lab value is flagged against a range in its own unit (ISSUE-1180).

The canonical ranges are in one unit per marker (Glucose 70 to 99 mg/dL), and
the flag was computed against them whatever unit the value was recorded in, so
a normal 5.2 mmol/L glucose was stored as low and a normal 145 g/L hemoglobin
as high. The canonical range now applies only when the value's unit is the
canonical one, a spelling of it, or converts to it; otherwise the lab-printed
range is used, and with none the value is left unflagged.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.health import csv_io
from istota.health import db as health_db
from istota.health._migrate import ensure_initialised
from istota.health.ocr import _sanity_check
from istota.health.routes import get_user_context, require_auth, router
from istota.health.units import convert_biomarker_value, same_unit
from istota.health.workspace import synthesize_health_context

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


SI_PANEL = [
    {"name": "Glucose", "value": 5.2, "unit": "mmol/L", "ref_range_low": 3.9, "ref_range_high": 5.5},
    {"name": "HDL", "value": 1.4, "unit": "mmol/L"},
    {"name": "Hemoglobin", "value": 145, "unit": "g/L"},
    {"name": "Creatinine", "value": 80, "unit": "umol/L", "ref_range_low": 62, "ref_range_high": 106},
]


def _flags(client, markers, sex="M"):
    client.put(BASE + "/settings", json={"sex": sex})
    pid = client.post(BASE + "/panels", json={"drawn_at": "2026-05-08", "lab_name": "Example Lab"}).json()["id"]
    resp = client.post(f"{BASE}/panels/{pid}/biomarkers", json={"biomarkers": markers, "confirm": True})
    assert resp.status_code == 200, resp.text
    detail = client.get(f"{BASE}/panels/{pid}").json()
    return {b["name"]: b["flag"] for b in detail["biomarkers"]}


def test_normal_si_values_are_not_flagged(client):
    assert _flags(client, SI_PANEL) == {
        "Glucose": None, "HDL": None, "Hemoglobin": None, "Creatinine": None,
    }


def test_abnormal_si_values_are_flagged_after_conversion(client):
    flags = _flags(client, [
        {"name": "Glucose", "value": 8.0, "unit": "mmol/L"},     # 144 mg/dL
        {"name": "Hemoglobin", "value": 110, "unit": "g/L"},     # 11 g/dL, under 13.5 for M
        {"name": "Creatinine", "value": 150, "unit": "µmol/L"},  # 1.7 mg/dL
    ])
    assert flags == {"Glucose": "H", "Hemoglobin": "L", "Creatinine": "H"}


def test_a_spelling_of_the_canonical_unit_still_flags(client):
    flags = _flags(client, [
        {"name": "Glucose", "value": 140, "unit": "mg/dl"},
        {"name": "WBC", "value": 15.0, "unit": "K/uL"},
    ])
    assert flags == {"Glucose": "H", "WBC": "H"}


def test_printed_us_spellings_keep_their_flag(client):
    flags = _flags(client, [
        {"name": "Iron", "value": 300, "unit": "mcg/dL"},
        {"name": "WBC", "value": 15.0, "unit": "Thousand/uL"},
        {"name": "Platelets", "value": 500, "unit": "10\u00b3/\u00b5L"},
        {"name": "RBC", "value": 7.0, "unit": "10^12/L"},
        {"name": "LDL", "value": 160, "unit": "mg/dL (calc)"},
        {"name": "eGFR", "value": 40, "unit": "mL/min/1.73"},
        {"name": "TSH", "value": 8.0, "unit": "mU/L"},
        {"name": "HbA1c", "value": 7.0, "unit": "% of total Hgb"},
    ])
    assert flags == {
        "Iron": "H", "WBC": "H", "Platelets": "H", "RBC": "H",
        "LDL": "H", "eGFR": "L", "TSH": "H", "HbA1c": "H",
    }


def test_the_trend_ignores_a_blank_unit_and_spelling(client):
    _flags(client, [{"name": "Glucose", "value": 5.0, "unit": ""}])
    _flags(client, [{"name": "Glucose", "value": 5.2, "unit": "mmol/l"}])
    _flags(client, [{"name": "Glucose", "value": 5.3, "unit": "mmol/L"}])
    trend = client.get(BASE + "/biomarkers/trend", params={"name": "Glucose"}).json()
    assert (trend["unit"], trend["ref_range_high"]) == ("mmol/l", 5.49)


def test_an_unconvertible_unit_falls_back_to_the_lab_range_or_none(client):
    flags = _flags(client, [
        # Calcium has no mmol/L conversion; the lab's own range decides.
        {"name": "Calcium", "value": 2.9, "unit": "mmol/L", "ref_range_low": 2.2, "ref_range_high": 2.6},
        # Vitamin D in nmol/L has no conversion here and no lab range.
        {"name": "Vitamin_D", "value": 25, "unit": "nmol/L"},
    ])
    assert flags == {"Calcium": "H", "Vitamin_D": None}


def test_equivalent_units_flag_like_the_canonical_one(client):
    flags = _flags(client, [
        {"name": "Sodium", "value": 150, "unit": "mEq/L"},
        {"name": "Ferritin", "value": 1000, "unit": "ug/L"},
    ])
    assert flags == {"Sodium": "H", "Ferritin": "H"}


def test_the_csv_import_flags_si_values_against_their_own_unit(ctx):
    text = (
        "Date,Lab,Glucose (mmol/L),Hgb (g/L),HDL (mmol/L)\n"
        "2026-03-01,Example Lab,5.2,145,1.4\n"
        "2026-04-01,Example Lab,8.0,110,1.4\n"
    )
    with health_db.connect(ctx.db_path) as conn:
        health_db.set_setting(conn, "sex", "M")
        csv_io.import_csv(conn, text)
        conn.commit()
        panels = sorted(health_db.list_panels(conn, include_drafts=False), key=lambda p: p.drawn_at)
        flags = [
            {b.name: b.flag for b in health_db.list_biomarkers_for_panel(conn, p.id)}
            for p in panels
        ]
    assert flags == [
        {"Glucose": None, "Hemoglobin": None, "HDL": None},
        {"Glucose": "H", "Hemoglobin": "L", "HDL": None},
    ]


def test_the_trend_range_is_in_the_points_unit(client):
    _flags(client, [{"name": "Glucose", "value": 5.2, "unit": "mmol/L"}])
    trend = client.get(BASE + "/biomarkers/trend", params={"name": "Glucose"}).json()
    assert trend["unit"] == "mmol/L"
    # Rounded for display: 70 and 99 mg/dL.
    assert (trend["ref_range_low"], trend["ref_range_high"]) == (3.88, 5.49)


def test_the_matrix_row_shows_the_recorded_unit(client):
    _flags(client, [{"name": "Glucose", "value": 5.2, "unit": "mmol/L"}])
    matrix = client.get(BASE + "/labs/matrix").json()
    rows = [m for c in matrix["categories"] for m in c["markers"] if m["name"] == "Glucose"]
    assert rows[0]["unit"] == "mmol/L"
    assert rows[0]["ref_range_high"] == 5.49


def test_the_extraction_sanity_check_reads_si_values_in_their_unit():
    refs = {"Glucose": {"name": "Glucose", "default_unit": "mg/dL", "ref_range_low": 70, "ref_range_high": 99}}
    assert _sanity_check([{"name": "Glucose", "value": 5.2, "unit": "mmol/L"}], refs) == []


def test_unit_helpers():
    assert same_unit("µmol/L", "umol/L") and same_unit("K/uL", "10^3/uL") and same_unit("IU/L", "U/L")
    assert not same_unit("mmol/L", "mg/dL")
    assert convert_biomarker_value("Creatinine", 88.4, "umol/L", "mg/dL") == pytest.approx(1.0)
    assert convert_biomarker_value("Glucose", 90, "mg/dl", "mmol/L") == pytest.approx(90 / 18.0182)
