"""The `browser.challenge_presses` doctor check (#1420).

The counting itself is in tests/test_browser_user_scope.py.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from istota import doctor
from istota.config import BrowserConfig, Config

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
HOUR_AGO = int(NOW.timestamp()) - 3600


def _presses(run, sites, *, cleared=0, cleared_at=None):
    return {"cleared": cleared, "failed": run, "failed_in_a_row": run, "failed_sites": sites,
            "last_cleared_at": cleared_at, "last_failed_at": HOUR_AGO if run else None}


@pytest.fixture
def check(monkeypatch):
    def run(presses, *, status=200, raises=None, enabled=True, probe=True, token_taken=True, body=None):
        calls = []

        def get(url, **kwargs):
            calls.append((url, kwargs.get("headers")))
            if raises:
                raise raises
            answer = {"status": "ok"}
            if token_taken:
                answer["cdp_last_error"] = ""
                if presses is not None:
                    answer["challenge_presses"] = presses
            return httpx.Response(status, json=answer if body is None else body)

        monkeypatch.setattr(httpx, "get", get)
        monkeypatch.setattr(doctor, "_utcnow", lambda: NOW)
        monkeypatch.setenv("ISTOTA_BROWSER_API_TOKEN", "t" * 32)
        config = Config()
        config.browser = BrowserConfig(enabled=enabled)
        return doctor.check_browser_challenge_presses(config, probe), calls

    return run


def test_a_run_of_failures_across_sites_warns(check):
    result, calls = check(_presses(5, 2, cleared=3, cleared_at=int(NOW.timestamp()) - 3 * 86400))
    assert result.status == doctor.WARN
    assert "5 presses in a row" in result.detail
    assert "at least 2 sites" in result.detail
    assert "2026-12-20 12:00 UTC" in result.detail
    assert "scripts/bump-chrome.sh --check" in result.remedy
    assert "istota-stack update" in result.remedy
    assert len(calls) == 1
    assert calls[0] == (Config().browser.api_url.rstrip("/") + "/health",
                        {"Authorization": "Bearer " + "t" * 32})


def test_with_no_clear_on_record_it_says_since_when_it_counts(check):
    result, _ = check(_presses(7, 3))
    assert result.status == doctor.WARN
    assert "none has cleared since the browser started" in result.detail


@pytest.mark.parametrize("run,sites", [
    (50, 1),   # one site that refuses, retried for ever
    (4, 2),    # two sites, each tried twice as the browse skill allows
    (4, 4),
    (9, 0),
])
def test_one_blocked_site_or_a_short_run_does_not(check, run, sites):
    result, _ = check(_presses(run, sites))
    assert result.status == doctor.OK
    assert "in a row" in result.detail


def test_presses_that_clear_are_ok(check):
    result, _ = check(_presses(0, 0, cleared=4, cleared_at=HOUR_AGO))
    assert result.status == doctor.OK
    assert "2026-12-23 11:00 UTC" in result.detail


def test_nothing_pressed_is_ok_and_says_the_count_is_young(check):
    result, _ = check(_presses(0, 0))
    assert result.status == doctor.OK
    assert "since the browser started" in result.detail


@pytest.mark.parametrize("presses", [None, "x", {}, {"failed_in_a_row": "9", "failed_sites": 2}])
def test_an_older_image_is_not_a_warning(check, presses):
    result, _ = check(presses)
    assert result.status == doctor.SKIP


def test_a_time_of_the_wrong_shape_does_not_break_it(check):
    presses = {**_presses(6, 2), "last_cleared_at": 10 ** 30}
    assert check(presses)[0].status == doctor.WARN


def test_other_checks_report_a_browser_that_does_not_answer(check):
    assert check(None, raises=httpx.ConnectError("down"))[0].status == doctor.SKIP
    assert check(None, status=503)[0].status == doctor.SKIP
    refused = check(_presses(9, 3), token_taken=False)[0]
    assert refused.status == doctor.SKIP and "browser.api_token" in refused.detail


def test_disabled_and_unprobed_ask_nothing(check):
    for kwargs in ({"enabled": False}, {"probe": False}):
        result, calls = check(_presses(9, 3), **kwargs)
        assert result.status == doctor.SKIP
        assert calls == []


def test_it_is_registered_for_deployments():
    assert "browser.challenge_presses" in [entry[0] for entry in doctor.CHECKS]
    assert doctor.CHECK_SCOPES["browser.challenge_presses"] == doctor.DEPLOYMENT
