"""Tests for the biomarker out-of-range explainer."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota import db
from istota.config import Config
from istota.health import db as health_db
from istota.health import explainer as health_explainer
from istota.health._migrate import ensure_initialised
from istota.health.models import HealthContext
from istota.health.routes import (
    get_user_context,
    require_auth,
    router,
)
from istota.health.workspace import synthesize_health_context
from istota.lib.rate_limit import SlidingWindow
from istota.health import explain_requests
from tests.support.web_requests import answer_at_once


_GOOD_JSON = (
    '{"summary": "Elevated CO2 (bicarbonate) can reflect a shift in '
    'acid-base balance; trends matter more than a single value.", '
    '"causes": ['
    '"Mild dehydration or chronic diuretic use may raise bicarbonate.",'
    '"Compensatory response to respiratory disorders is common.",'
    '"Some antacids and supplements can elevate CO2 readings."'
    '], '
    '"mitigations": ['
    '"Consider a repeat test in a few weeks to confirm the trend.",'
    '"Review hydration and medications with your prescriber.",'
    '"Discuss the result with your healthcare provider for context."'
    ']}'
)


@pytest.fixture(autouse=True)
def _no_run_held(monkeypatch):
    """The hold is in memory by database path, and pytest hands a passed test's
    directory to the next one where it removes them."""
    monkeypatch.setattr(health_explainer, "_runs", SlidingWindow(health_explainer.RETRY_AFTER_SECONDS, 1))


@pytest.fixture
def ctx(tmp_path):
    c = synthesize_health_context("alice", tmp_path / "workspace")
    ensure_initialised(c)
    return c


@pytest.fixture
def config(tmp_path, monkeypatch) -> Config:
    """With a daemon that answers each request as it is left."""
    path = tmp_path / "istota.db"
    db.init_db(path)
    answer_at_once(monkeypatch, explain_requests.LANE)
    return Config(db_path=path, temp_dir=tmp_path / "tmp")


@pytest.fixture
def client(ctx: HealthContext, config) -> TestClient:
    app = FastAPI()
    app.state.istota_config = config
    app.include_router(router, prefix="/istota/api/health")
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_context] = lambda: ctx
    return TestClient(app)


class TestParseResponse:
    def test_good_object(self):
        out = health_explainer._parse_response(_GOOD_JSON)
        assert out is not None
        assert out["summary"].startswith("Elevated CO2")
        assert len(out["causes"]) == 3
        assert len(out["mitigations"]) == 3

    def test_strips_code_fences(self):
        raw = "```json\n" + _GOOD_JSON + "\n```"
        out = health_explainer._parse_response(raw)
        assert out is not None

    def test_only_the_fence_strip_can_parse_this_one(self):
        """The discriminating case ``test_strips_code_fences`` is missing.

        That one passes with the fence stripping removed entirely, because
        ``_parse_response``'s own widest-``{...}`` fallback rescues it — so
        it cannot fail for the reason it was written. Found by making
        ``llm_json.strip_fences`` a no-op as a control while F38 was
        extracted.

        Here the trailing prose carries a ``{`` of its own, so the fallback
        spans past the fence and produces invalid JSON.
        """
        raw = "```json\n" + _GOOD_JSON + "\n```\n\nHope that {helps}.\n"
        out = health_explainer._parse_response(raw)
        assert out is not None
        assert out["summary"].startswith("Elevated CO2")

    def test_rejects_missing_summary(self):
        bad = '{"causes": ["a", "b", "c"], "mitigations": ["x", "y", "z"]}'
        assert health_explainer._parse_response(bad) is None

    def test_rejects_empty_lists(self):
        bad = '{"summary": "abc", "causes": [], "mitigations": ["x"]}'
        assert health_explainer._parse_response(bad) is None

    def test_garbage_returns_none(self):
        assert health_explainer._parse_response("not json") is None

    def test_a_brace_run_with_no_closer_parses_in_time(self):
        """ISSUE-1237: its own `\\{.*\\}` fallback was quadratic here."""
        started = time.monotonic()
        assert health_explainer._parse_response("{" * 150_000) is None
        assert time.monotonic() - started < 2.0


class TestGetOrGenerate:
    def test_generates_and_caches(self, ctx, config):
        with patch.object(health_explainer, "_call_brain", return_value=_GOOD_JSON):
            first = health_explainer.get_or_generate(
                ctx,
                name="CO2", display_name="CO2 (Bicarbonate)",
                direction="high", unit="mmol/L", ref_low=22, ref_high=29,
                category="CMP", config=config,
            )
        assert first["source"] == "generated"
        assert first["summary"].startswith("Elevated CO2")
        assert first["disclaimer"]

        # Second call must come from cache without invoking the brain.
        with patch.object(
            health_explainer, "_call_brain",
            side_effect=AssertionError("should not be called"),
        ):
            second = health_explainer.get_or_generate(
                ctx,
                name="CO2", display_name="CO2 (Bicarbonate)",
                direction="high", unit="mmol/L", ref_low=22, ref_high=29,
                category="CMP", config=config,
            )
        assert second["source"] == "cache"
        assert second["summary"] == first["summary"]

    def test_fallback_when_brain_missing(self, ctx, config):
        with patch.object(health_explainer, "_call_brain", return_value=None):
            out = health_explainer.get_or_generate(
                ctx,
                name="CO2", display_name="CO2 (Bicarbonate)",
                direction="high", unit="mmol/L", ref_low=22, ref_high=29,
                config=config,
            )
        assert out["source"] == "fallback"
        assert out["summary"]
        assert len(out["causes"]) >= 1
        assert len(out["mitigations"]) >= 1
        # Still the fallback, not something stored as if it were an answer.
        with patch.object(health_explainer, "_call_brain", return_value=None):
            again = health_explainer.get_or_generate(
                ctx,
                name="CO2", display_name="CO2 (Bicarbonate)",
                direction="high", unit="mmol/L", ref_low=22, ref_high=29,
                config=config,
            )
        assert again["source"] == "fallback"

    def test_fallback_on_unusable_brain_output(self, ctx, config):
        with patch.object(
            health_explainer, "_call_brain",
            return_value='{"summary": "ok"}',  # missing causes + mitigations
        ):
            out = health_explainer.get_or_generate(
                ctx,
                name="LDL", display_name="LDL Cholesterol",
                direction="high", unit="mg/dL", ref_low=None, ref_high=100,
                config=config,
            )
        assert out["source"] == "fallback"

    def test_invalid_direction_raises(self, ctx):
        with pytest.raises(ValueError):
            health_explainer.get_or_generate(
                ctx, name="CO2", display_name="CO2",
                direction="weird", unit="mmol/L", ref_low=22, ref_high=29,
            )


def _explain(ctx, config, *, name="CO2", direction="high"):
    return health_explainer.get_or_generate(
        ctx, name=name, display_name=name, direction=direction,
        unit="mmol/L", ref_low=22, ref_high=29, config=config,
    )


class TestHoldOffAfterFailure:
    """ISSUE-1433: every visit after a failed answer started another run."""

    @pytest.mark.parametrize("bad", [None, "not json", '{"summary": "ok"}'])
    def test_a_failure_is_not_retried_until_the_hold_ends(self, ctx, config, bad):
        now = 1000.0
        with (
            patch.object(health_explainer, "monotonic", side_effect=lambda: now),
            patch.object(health_explainer, "_call_brain", return_value=bad) as brain,
        ):
            assert _explain(ctx, config)["source"] == "fallback"
            assert _explain(ctx, config)["source"] == "fallback"
            assert brain.call_count == 1

            now += health_explainer.RETRY_AFTER_SECONDS + 1
            brain.return_value = _GOOD_JSON
            assert _explain(ctx, config)["source"] == "generated"
            assert brain.call_count == 2
            assert _explain(ctx, config)["source"] == "cache"

    def test_the_hold_is_per_user_marker_and_direction(self, ctx, config, tmp_path):
        other = synthesize_health_context("bob", tmp_path / "other")
        ensure_initialised(other)
        with patch.object(health_explainer, "_call_brain", return_value=None) as brain:
            _explain(ctx, config)
            _explain(ctx, config, direction="low")
            _explain(ctx, config, name="LDL")
            _explain(other, config)
        assert brain.call_count == 4

    @pytest.mark.parametrize("answer,sources", [
        (_GOOD_JSON, ["cache", "generated"]),
        (None, ["fallback", "fallback"]),
    ])
    def test_two_requests_at_once_start_one_run(self, ctx, config, answer, sources):
        started, release = threading.Event(), threading.Event()
        second_run = threading.Event()
        calls = []

        def slow(*args, **kwargs):
            calls.append(1)
            if len(calls) > 1:
                second_run.set()
            started.set()
            assert release.wait(10)
            return answer

        with (
            patch.object(health_explainer, "_call_brain", side_effect=slow),
            ThreadPoolExecutor(2) as pool,
        ):
            first = pool.submit(_explain, ctx, config)
            assert started.wait(10)
            second = pool.submit(_explain, ctx, config)
            second_run.wait(0.3)
            release.set()
            got = sorted([first.result(10)["source"], second.result(10)["source"]])
        assert len(calls) == 1
        assert got == sources


def _add_result(ctx, name, *, draft=False):
    with health_db.connect(ctx.db_path) as conn:
        panel = health_db.insert_panel(conn, drawn_at="2026-01-05", draft=draft)
        health_db.insert_biomarker(
            conn, panel_id=panel, name=name, value=12.0, unit="U/L", flag="H",
        )
        conn.commit()


class TestRoute:
    def _get(self, client, name, answer=_GOOD_JSON):
        with patch.object(
            health_explainer, "_call_brain", return_value=answer,
        ) as brain:
            resp = client.get(
                f"/istota/api/health/biomarkers/{name}/explainer?direction=high",
            )
        return resp, brain.call_count

    def test_an_unknown_name_is_refused_without_a_run(self, client):
        resp, runs = self._get(client, "Not%20A%20Marker")
        assert resp.status_code == 404
        assert resp.json()["error"]
        assert runs == 0

    def test_a_marker_only_in_a_draft_is_refused(self, client, ctx):
        _add_result(ctx, "Examplase", draft=True)
        resp, runs = self._get(client, "Examplase")
        assert (resp.status_code, runs) == (404, 0)

    # The slash is a name labs do print, and it arrives as %2F.
    @pytest.mark.parametrize("name,quoted", [
        ("Examplase", "Examplase"), ("Example A/B Ratio", "Example%20A%2FB%20Ratio"),
    ])
    def test_the_users_own_marker_with_no_reference_row_works(
        self, client, ctx, name, quoted,
    ):
        _add_result(ctx, name)
        resp, runs = self._get(client, quoted)
        assert (resp.status_code, runs) == (200, 1)
        assert resp.json()["name"] == name
        assert resp.json()["source"] == "generated"

    def test_a_case_variant_of_a_reference_name_works(self, client):
        resp, runs = self._get(client, "hemoglobin")
        assert (resp.status_code, runs) == (200, 1)
        assert resp.json()["name"] == "Hemoglobin"

    def test_route_returns_payload(self, client):
        with patch.object(health_explainer, "_call_brain", return_value=_GOOD_JSON):
            resp = client.get(
                "/istota/api/health/biomarkers/CO2/explainer?direction=high",
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["name"] == "CO2"
        assert body["direction"] == "high"
        assert "discuss" in body["mitigations"][2].lower() or body["mitigations"]
        assert body["disclaimer"]

    def test_route_validates_direction(self, client):
        resp = client.get(
            "/istota/api/health/biomarkers/CO2/explainer?direction=weird",
        )
        assert resp.status_code == 400

    def test_route_uses_alias_resolution(self, client):
        # "Hgb" → Hemoglobin via alias map; the route should canonicalize.
        with patch.object(health_explainer, "_call_brain", return_value=_GOOD_JSON):
            resp = client.get(
                "/istota/api/health/biomarkers/Hgb/explainer?direction=low",
            )
        assert resp.status_code == 200
        assert resp.json()["name"] == "Hemoglobin"
