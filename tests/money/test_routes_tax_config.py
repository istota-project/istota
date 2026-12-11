"""Tests for the tax override API.

The DB tables and half the endpoints existed and worked; nothing in the frontend
called any of them, so the override mechanism was half built and never
surfaced. These cover the parts that make it usable: the state setting, the
resolved-rates endpoint that says where each figure came from, and CRUD keyed
on the three dimensions a bracket actually has.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.money import config_store
from istota.money.cli import UserContext
from istota.money.core.models import EarnerInputs, TaxConfig
from istota.money.routes import get_user_config, require_auth, router

API = "/istota/api/money"


@pytest.fixture
def ctx(tmp_path: Path) -> UserContext:
    data_dir = tmp_path / "money"
    db_path = data_dir / "data" / "money.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    config_store.init_db(db_path)
    return UserContext(data_dir=data_dir, ledgers=[], db_path=db_path)


@pytest.fixture
def client(ctx: UserContext) -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix=API)
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_config] = lambda: ctx
    return TestClient(app)


class TestStateSetting:
    def test_state_round_trips(self, ctx, client):
        assert client.put(f"{API}/config/tax", json={"state": "CA"}).status_code == 200
        assert client.get(f"{API}/config/tax").json()["tax"]["state"] == "CA"

    def test_state_is_normalized(self, client):
        client.put(f"{API}/config/tax", json={"state": "ny"})
        assert client.get(f"{API}/config/tax").json()["tax"]["state"] == "NY"

    def test_state_can_be_cleared(self, client):
        # "" is a real choice — no state tax — not an unset field.
        client.put(f"{API}/config/tax", json={"state": "CA"})
        client.put(f"{API}/config/tax", json={"state": ""})
        assert client.get(f"{API}/config/tax").json()["tax"]["state"] == ""

    def test_unknown_state_rejected(self, client):
        resp = client.put(f"{API}/config/tax", json={"state": "ZZ"})
        assert resp.status_code == 400
        assert "ZZ" in resp.json()["error"]

    def test_defaults_to_empty(self, client):
        assert client.get(f"{API}/config/tax").json()["tax"]["state"] == ""

    def test_null_state_clears_it(self, client):
        client.put(f"{API}/config/tax", json={"state": "CA"})
        assert client.put(f"{API}/config/tax", json={"state": None}).status_code == 200
        assert client.get(f"{API}/config/tax").json()["tax"]["state"] == ""

    @pytest.mark.parametrize("body", [
        {"state": False}, {"state": 5},
        {"filing_status": None}, {"filing_status": "MFJ"},
        {"tax_year": None}, {"tax_year": True}, {"tax_year": 0},
    ])
    def test_a_value_the_estimate_cannot_use_is_refused(self, client, body):
        # ISSUE-1055: one check shared with `tax set` and the config import.
        resp = client.put(f"{API}/config/tax", json=body)
        assert resp.status_code == 400
        assert client.get(f"{API}/config/tax").json()["tax"]["state"] == ""


class TestJurisdictionRegistry:
    def test_lists_all_jurisdictions(self, client):
        body = client.get(f"{API}/config/tax/jurisdictions").json()
        assert body["status"] == "ok"
        assert len(body["jurisdictions"]) == 51

    def test_entries_carry_name_and_taxes_income(self, client):
        by_code = {
            j["code"]: j
            for j in client.get(f"{API}/config/tax/jurisdictions").json()["jurisdictions"]
        }
        assert by_code["CA"]["name"] == "California"
        assert by_code["CA"]["taxes_income"] is True
        assert by_code["TX"]["taxes_income"] is False

    def test_flags_which_states_ship_bundled_data(self, client):
        # Drives the "selectable, but you will need to enter brackets" hint on
        # the settings page, so a user is told before they pick rather than
        # after.
        by_code = {
            j["code"]: j
            for j in client.get(f"{API}/config/tax/jurisdictions").json()["jurisdictions"]
        }
        assert by_code["CA"]["has_bundled_data"] is True
        assert by_code["TX"]["has_bundled_data"] is False

    def test_carries_the_filing_statuses_with_their_labels(self, client):
        # The settings page takes its options from here rather than holding a
        # second copy of the list.
        body = client.get(f"{API}/config/tax/jurisdictions").json()
        assert body["filing_statuses"] == [
            {"value": "single", "label": "Single"},
            {"value": "mfj", "label": "Married filing jointly"},
            {"value": "mfs", "label": "Married filing separately"},
            {"value": "hoh", "label": "Head of household"},
        ]

    def test_carries_the_safe_harbor_agi_threshold_per_status(self, client):
        body = client.get(f"{API}/config/tax/jurisdictions").json()
        assert body["safe_harbor_agi_threshold"] == {
            "single": 150_000, "mfj": 150_000, "mfs": 75_000, "hoh": 150_000,
        }


class TestFilingStatusSetting:
    @pytest.mark.parametrize("status", ["single", "mfj", "mfs", "hoh"])
    def test_each_of_the_four_round_trips(self, client, status):
        resp = client.put(f"{API}/config/tax", json={"filing_status": status})
        assert resp.status_code == 200
        assert client.get(f"{API}/config/tax").json()["tax"]["filing_status"] == status

    def test_a_fifth_status_is_refused(self, client):
        client.put(f"{API}/config/tax", json={"filing_status": "hoh"})
        resp = client.put(f"{API}/config/tax", json={"filing_status": "qss"})
        assert resp.status_code == 400
        assert "qss" in resp.json()["error"]
        assert client.get(f"{API}/config/tax").json()["tax"]["filing_status"] == "hoh"

    def test_the_estimate_reports_the_label_and_threshold(self, ctx, client):
        config_store.save_tax(
            ctx.db_path, TaxConfig(tax_year=2026, filing_status="mfs"),
        )
        body = client.get(f"{API}/tax/estimate").json()
        assert body["filing_status"] == "mfs"
        assert body["filing_status_label"] == "Married filing separately"
        assert body["safe_harbor_agi_threshold"] == 75_000


class TestResolvedRates:
    def test_reports_the_figures_actually_in_use(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": "CA"})
        body = client.get(f"{API}/config/tax/resolved").json()
        assert body["status"] == "ok"
        fed = body["federal"]
        assert fed["standard_deduction"]["value"] == 32_200
        assert fed["standard_deduction"]["overridden"] is False
        assert fed["brackets"]["value"][0] == [0, 0.10]

    def test_names_the_source_per_jurisdiction(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": "CA"})
        body = client.get(f"{API}/config/tax/resolved").json()
        assert "Rev. Proc. 2025-32" in body["federal"]["provenance"]["source"]
        assert body["federal"]["provenance"]["verified_on"]

    def test_reports_the_year_actually_used(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2031})
        prov = client.get(f"{API}/config/tax/resolved").json()["federal"]["provenance"]
        assert prov["requested_year"] == 2031
        assert prov["year"] == 2026
        assert prov["is_fallback"] is True

    def test_an_override_is_flagged_per_field(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026})
        client.put(
            f"{API}/config/tax/schedules/2026/federal/mfj",
            json={"standard_deduction": 40_000},
        )
        fed = client.get(f"{API}/config/tax/resolved").json()["federal"]
        assert fed["standard_deduction"]["value"] == 40_000
        assert fed["standard_deduction"]["overridden"] is True
        # The neighbouring field is untouched, so it must not read as overridden.
        assert fed["brackets"]["overridden"] is False

    def test_payroll_is_reported_with_its_overrides(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026})
        body = client.get(f"{API}/config/tax/resolved").json()
        assert body["payroll"]["ss_wage_base"]["value"] == 184_500
        assert body["payroll"]["ss_wage_base"]["overridden"] is False

    def test_payroll_override_is_flagged(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026})
        client.put(f"{API}/config/tax/years/2026", json={"ss_wage_base": 200_000})
        body = client.get(f"{API}/config/tax/resolved").json()
        assert body["payroll"]["ss_wage_base"]["value"] == 200_000
        assert body["payroll"]["ss_wage_base"]["overridden"] is True

    def test_no_state_reports_none(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": ""})
        assert client.get(f"{API}/config/tax/resolved").json()["state"] is None

    def test_state_without_data_reports_unavailable(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": "NY"})
        state = client.get(f"{API}/config/tax/resolved").json()["state"]
        assert state["code"] == "NY"
        assert state["available"] is False
        assert state["reason"] == "no_brackets"

    def test_no_income_tax_state_reports_its_own_reason(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": "TX"})
        state = client.get(f"{API}/config/tax/resolved").json()["state"]
        assert state["available"] is False
        assert state["reason"] == "no_income_tax"

    def test_an_override_makes_an_unbundled_state_available(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": "NY"})
        client.put(
            f"{API}/config/tax/schedules/2026/NY/mfj",
            json={"brackets": [[0, 0.04]], "standard_deduction": 16_050},
        )
        state = client.get(f"{API}/config/tax/resolved").json()["state"]
        assert state["available"] is True
        assert state["standard_deduction"]["value"] == 16_050
        assert state["standard_deduction"]["overridden"] is True

    def test_year_and_status_are_overridable_by_query(self, client):
        # The settings page edits a year the user is not currently filing for.
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": "CA"})
        body = client.get(
            f"{API}/config/tax/resolved?year=2025&filing_status=single"
        ).json()
        assert body["federal"]["standard_deduction"]["value"] == 15_750
        assert body["state"]["standard_deduction"]["value"] == 5_706

    def test_bad_filing_status_rejected(self, client):
        assert client.get(
            f"{API}/config/tax/resolved?filing_status=qss"
        ).status_code == 400


class TestResolvedSafeHarborRule:
    """The state block names the state's own safe-harbor rule (#1075)."""

    def _state(self, client, query=""):
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": "CA"})
        return client.get(f"{API}/config/tax/resolved{query}").json()["state"]

    def test_a_bundled_rule_for_the_requested_status(self, client):
        state = self._state(client)
        rule = state["safe_harbor"]
        assert rule["current_year_share"] == 0.90
        assert rule["prior_year"] == {
            "share": 1.00, "higher_share": 1.10, "higher_when_agi_over": 150_000,
            "agi_basis": "state", "excluded_when_current_agi_at_least": 1_000_000,
        }
        assert "540-ES" in rule["provenance"]["source"]
        assert rule["provenance"]["year"] == 2026
        assert state["safe_harbor_omitted_reason"] == ""
        mfs = self._state(client, "?filing_status=mfs")["safe_harbor"]["prior_year"]
        assert mfs["higher_when_agi_over"] == 75_000
        assert mfs["excluded_when_current_agi_at_least"] == 500_000

    def test_a_rule_with_no_higher_tier(self, client):
        prior = self._state(client, "?state=GA")["safe_harbor"]["prior_year"]
        assert prior["share"] == 1.00
        assert prior["higher_share"] is None
        assert prior["agi_basis"] is None

    @pytest.mark.parametrize("code", ["NY", "TX", "ZZ"])
    def test_no_rule_is_null(self, client, code):
        state = self._state(client, f"?state={code}")
        assert state["safe_harbor"] is None
        assert state["safe_harbor_omitted_reason"] == ""

    def test_an_omitted_rule_says_why(self, client, monkeypatch):
        import copy
        import json

        from istota.money import routes
        from istota.money.core import tax_data

        raw = copy.deepcopy(json.loads(tax_data.DATA_PATH.read_text(encoding="utf-8")))
        del raw["states"]["CO"]["safe_harbor"]
        raw["omitted_safe_harbor"]["CO"] = "Not confirmed for this test."
        rates = tax_data.TaxRates(raw)
        monkeypatch.setattr(routes, "load_tax_rates", lambda: rates)
        state = self._state(client, "?state=CO")
        assert state["available"] is True
        assert state["safe_harbor"] is None
        assert state["safe_harbor_omitted_reason"] == "Not confirmed for this test."

    def test_the_estimate_carries_the_rule(self, ctx, client):
        config_store.save_tax(
            ctx.db_path, TaxConfig(tax_year=2026, filing_status="single", state="CO"),
        )
        body = client.get(f"{API}/tax/estimate").json()
        assert body["state_safe_harbor"]["bundled"] is True
        assert body["state_safe_harbor"]["current_year_share"] == 0.70
        assert body["state_required_annual_payment"]["current_share"] == 0.70


class TestScheduleCrud:
    def test_upsert_and_list(self, client):
        resp = client.put(
            f"{API}/config/tax/schedules/2026/CA/mfj",
            json={"standard_deduction": 11_000, "brackets": [[0, 0.01]]},
        )
        assert resp.json()["state"] == "created"
        rows = client.get(f"{API}/config/tax/schedules").json()["schedules"]
        assert len(rows) == 1
        assert rows[0]["jurisdiction"] == "CA"
        assert rows[0]["filing_status"] == "mfj"
        assert rows[0]["brackets"] == [[0, 0.01]]

    def test_merge_leaves_the_other_field_alone(self, client):
        client.put(
            f"{API}/config/tax/schedules/2026/CA/mfj", json={"brackets": [[0, 0.01]]},
        )
        client.put(
            f"{API}/config/tax/schedules/2026/CA/mfj", json={"standard_deduction": 11_000},
        )
        rows = client.get(f"{API}/config/tax/schedules").json()["schedules"]
        assert rows[0]["brackets"] == [[0, 0.01]]
        assert rows[0]["standard_deduction"] == 11_000

    def test_delete_reverts_to_bundled(self, client):
        client.put(
            f"{API}/config/tax/schedules/2026/CA/mfj", json={"standard_deduction": 11_000},
        )
        assert client.delete(
            f"{API}/config/tax/schedules/2026/CA/mfj"
        ).json()["removed"] is True
        assert client.get(f"{API}/config/tax/schedules").json()["schedules"] == []

    def test_delete_missing_is_not_an_error(self, client):
        resp = client.delete(f"{API}/config/tax/schedules/2026/CA/mfj")
        assert resp.status_code == 200
        assert resp.json()["removed"] is False

    def test_unknown_jurisdiction_rejected(self, client):
        resp = client.put(
            f"{API}/config/tax/schedules/2026/Narnia/mfj",
            json={"standard_deduction": 1},
        )
        assert resp.status_code == 400

    def test_unknown_filing_status_rejected(self, client):
        resp = client.put(
            f"{API}/config/tax/schedules/2026/CA/qss", json={"standard_deduction": 1},
        )
        assert resp.status_code == 400

    def test_unknown_body_key_rejected(self, client):
        resp = client.put(
            f"{API}/config/tax/schedules/2026/CA/mfj", json={"nope": 1},
        )
        assert resp.status_code == 400

    def test_malformed_brackets_rejected(self, client):
        # Brackets reach `apply_brackets`, which indexes b[0]/b[1]; a ragged
        # pair would fail there rather than here, mid-estimate.
        for bad in ([[0]], [["x", 0.1]], [0.1], "nope", [[0, 0.1], [0]]):
            resp = client.put(
                f"{API}/config/tax/schedules/2026/CA/mfj", json={"brackets": bad},
            )
            assert resp.status_code == 400, bad

    def test_unsorted_brackets_rejected(self, client):
        # `apply_brackets` walks the pairs in order and would compute a
        # nonsense figure rather than refusing.
        resp = client.put(
            f"{API}/config/tax/schedules/2026/CA/mfj",
            json={"brackets": [[100, 0.1], [0, 0.2]]},
        )
        assert resp.status_code == 400

    def test_negative_standard_deduction_rejected(self, client):
        resp = client.put(
            f"{API}/config/tax/schedules/2026/CA/mfj",
            json={"standard_deduction": -1},
        )
        assert resp.status_code == 400

    def test_out_of_range_rate_rejected(self, client):
        resp = client.put(
            f"{API}/config/tax/schedules/2026/CA/mfj",
            json={"brackets": [[0, 1.5]]},
        )
        assert resp.status_code == 400

    def test_empty_brackets_clears_rather_than_storing_nothing(self, client):
        client.put(
            f"{API}/config/tax/schedules/2026/CA/mfj",
            json={"brackets": [[0, 0.01]], "standard_deduction": 11_000},
        )
        client.put(
            f"{API}/config/tax/schedules/2026/CA/mfj", json={"brackets": None},
        )
        rows = client.get(f"{API}/config/tax/schedules").json()["schedules"]
        assert rows[0]["brackets"] is None
        assert rows[0]["standard_deduction"] == 11_000


class TestOverridesReachTheEstimate:
    def test_a_federal_override_changes_the_estimate(self, ctx, client):
        config_store.save_tax(
            ctx.db_path, TaxConfig(tax_year=2026, filing_status="mfj", state="CA"),
        )
        before = client.get(f"{API}/tax/estimate").json()
        client.put(
            f"{API}/config/tax/schedules/2026/federal/mfj",
            json={"standard_deduction": 100_000},
        )
        after = client.get(f"{API}/tax/estimate").json()
        assert before["federal_standard_deduction"] == 32_200
        assert after["federal_standard_deduction"] == 100_000


class TestResolvedStateOverride:
    """The settings page previews a state before it is saved."""

    def test_state_is_overridable_by_query(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": "CA"})
        body = client.get(f"{API}/config/tax/resolved?state=PA").json()
        assert body["state"]["code"] == "PA"
        assert body["state"]["starts_from"] == "gross_compensation"
        assert body["state"]["brackets"]["value"] == [[0, 0.0307]]

    def test_empty_state_query_means_no_state_not_the_saved_one(self, client):
        # "" is a real selection. Keying on falsiness would fall back to the
        # configured state and show California under "No state income tax".
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": "CA"})
        assert client.get(f"{API}/config/tax/resolved?state=").json()["state"] is None

    def test_omitting_state_uses_the_configured_one(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026, "state": "CA"})
        assert client.get(f"{API}/config/tax/resolved").json()["state"]["code"] == "CA"

    def test_state_query_is_normalized(self, client):
        body = client.get(f"{API}/config/tax/resolved?state=co").json()
        assert body["state"]["code"] == "CO"


class TestWriteValidationHardening:
    """Values that pass validation but break the read path are worse than 400s.

    Starlette renders with `allow_nan=False`, so a stored Infinity raises on the
    way out — 500ing both the estimate and the settings page's own loader, which
    leaves no UI route back to the value that broke it.
    """

    # Sent as a raw body: httpx refuses to *serialize* a non-finite float, but
    # `json.loads` accepts the `Infinity` / `NaN` literals by default, so this
    # is exactly what reaches the route from any client that emits them.
    JSON_HEADERS = {"Content-Type": "application/json"}

    @pytest.mark.parametrize("literal", ["Infinity", "-Infinity", "NaN"])
    def test_non_finite_standard_deduction_rejected(self, client, literal):
        resp = client.put(
            f"{API}/config/tax/schedules/2026/federal/mfj",
            content='{"standard_deduction": %s}' % literal,
            headers=self.JSON_HEADERS,
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("literal", ["Infinity", "NaN"])
    def test_non_finite_bracket_rejected(self, client, literal):
        assert client.put(
            f"{API}/config/tax/schedules/2026/federal/mfj",
            content='{"brackets": [[0, 0.1], [%s, 0.2]]}' % literal,
            headers=self.JSON_HEADERS,
        ).status_code == 400
        assert client.put(
            f"{API}/config/tax/schedules/2026/federal/mfj",
            content='{"brackets": [[0, %s]]}' % literal,
            headers=self.JSON_HEADERS,
        ).status_code == 400

    def test_the_read_path_survives_a_rejected_write(self, ctx, client):
        config_store.save_tax(
            ctx.db_path, TaxConfig(tax_year=2026, filing_status="mfj", state="CA"),
        )
        client.put(
            f"{API}/config/tax/schedules/2026/federal/mfj",
            content='{"standard_deduction": Infinity}',
            headers=self.JSON_HEADERS,
        )
        assert client.get(f"{API}/config/tax/resolved").status_code == 200
        assert client.get(f"{API}/tax/estimate").status_code == 200

    def test_out_of_range_tax_year_rejected(self, client):
        # `is_stale` builds date(tax_year, 1, 1), which raises outside 1-9999 —
        # and that raise lands in the estimate, not at the edit that caused it.
        for bad in (99_999, 0, -5, "2026", 2026.5, True):
            assert client.put(
                f"{API}/config/tax", json={"tax_year": bad},
            ).status_code == 400, bad

    def test_a_valid_year_still_saves(self, client):
        assert client.put(
            f"{API}/config/tax", json={"tax_year": 2027},
        ).status_code == 200


class TestUnknownStoredState:
    """A state code the registry doesn't know must not break the page that fixes it."""

    def test_resolved_reports_unknown_rather_than_500ing(self, ctx, client):
        # Written straight to the store, as a pre-validation config or a stale
        # migration could leave it.
        config_store.save_tax(
            ctx.db_path, TaxConfig(tax_year=2026, filing_status="mfj", state="ZZ"),
        )
        resp = client.get(f"{API}/config/tax/resolved")
        assert resp.status_code == 200
        state = resp.json()["state"]
        assert state["code"] == "ZZ"
        assert state["available"] is False
        assert state["reason"] == "unknown_state"

    def test_unknown_state_query_reports_rather_than_500ing(self, client):
        resp = client.get(f"{API}/config/tax/resolved?state=ZZ")
        assert resp.status_code == 200
        assert resp.json()["state"]["reason"] == "unknown_state"

    def test_the_estimate_also_survives_it(self, ctx, client):
        config_store.save_tax(
            ctx.db_path, TaxConfig(tax_year=2026, filing_status="mfj", state="ZZ"),
        )
        body = client.get(f"{API}/tax/estimate").json()
        assert body["state_available"] is False
        assert body["state_unavailable_reason"] == "unknown_state"


class TestPayrollOverrideCanBeCleared:
    def test_null_clears_a_payroll_override(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026})
        client.put(f"{API}/config/tax/years/2026", json={"ss_wage_base": 999_999})
        assert client.get(
            f"{API}/config/tax/resolved"
        ).json()["payroll"]["ss_wage_base"]["value"] == 999_999

        client.put(f"{API}/config/tax/years/2026", json={"ss_wage_base": None})
        resolved = client.get(f"{API}/config/tax/resolved").json()
        assert resolved["payroll"]["ss_wage_base"]["value"] == 184_500
        assert resolved["payroll"]["ss_wage_base"]["overridden"] is False

    def test_clearing_one_field_leaves_the_others(self, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2026})
        client.put(
            f"{API}/config/tax/years/2026",
            json={"ss_wage_base": 999_999, "ss_rate": 0.2},
        )
        client.put(f"{API}/config/tax/years/2026", json={"ss_wage_base": None})
        payroll = client.get(f"{API}/config/tax/resolved").json()["payroll"]
        assert payroll["ss_wage_base"]["overridden"] is False
        assert payroll["ss_rate"]["value"] == 0.2


class TestChangingTheYearLeavesPayrollOverrides:
    """ISSUE-1153: the payroll overrides belong to the year they were entered for."""

    def test_changing_the_year_does_not_carry_payroll_overrides(self, ctx, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2025})
        assert client.put(
            f"{API}/config/tax/years/2025", json={"ss_wage_base": 176100},
        ).status_code == 200
        client.put(f"{API}/config/tax", json={"tax_year": 2026})
        rows = {r["tax_year"]: r for r in config_store.list_tax_year_rates(ctx.db_path)}
        assert 2026 not in rows or rows[2026]["ss_wage_base"] is None, rows.get(2026)
        assert rows[2025]["ss_wage_base"] == 176100
        payroll = client.get(f"{API}/config/tax/resolved").json()["payroll"]
        assert payroll["ss_wage_base"]["value"] == 184_500
        assert payroll["ss_wage_base"]["overridden"] is False

    def test_changing_the_year_does_not_overwrite_the_new_years_own_override(self, ctx, client):
        client.put(f"{API}/config/tax", json={"tax_year": 2025})
        client.put(f"{API}/config/tax/years/2025", json={"ss_wage_base": 176100})
        client.put(f"{API}/config/tax/years/2026", json={"ss_rate": 0.124, "ss_wage_base": 184500})
        client.put(f"{API}/config/tax", json={"tax_year": 2026})
        rows = {r["tax_year"]: r for r in config_store.list_tax_year_rates(ctx.db_path)}
        assert rows[2026]["ss_wage_base"] == 184500, rows[2026]


class TestJurisdictionsRequiresAuth:
    def test_route_carries_the_auth_dependency(self):
        # Every other money route chains to require_auth via get_user_config;
        # this one is static reference data but must not be the one exception.
        from istota.money.routes import api_config_tax_jurisdictions
        import inspect

        params = inspect.signature(api_config_tax_jurisdictions).parameters
        assert "user_ctx" in params


class TestPayrollWriteValidation:
    """The payroll endpoint validated nothing, unlike its schedules sibling.

    A string in a REAL column comes back as a string, and `compute_se_tax`
    multiplies it — so one bad write 500s every subsequent estimate, with no UI
    route to the value that did it.
    """

    def test_non_numeric_rejected(self, client):
        assert client.put(
            f"{API}/config/tax/years/2026", json={"ss_rate": "abc"},
        ).status_code == 400

    def test_negative_rejected(self, client):
        assert client.put(
            f"{API}/config/tax/years/2026", json={"ss_wage_base": -5},
        ).status_code == 400

    def test_non_finite_rejected(self, client):
        assert client.put(
            f"{API}/config/tax/years/2026",
            content='{"ss_wage_base": Infinity}',
            headers={"Content-Type": "application/json"},
        ).status_code == 400

    def test_bool_rejected(self, client):
        assert client.put(
            f"{API}/config/tax/years/2026", json={"ss_rate": True},
        ).status_code == 400

    def test_the_estimate_survives_a_rejected_write(self, ctx, client):
        config_store.save_tax(
            ctx.db_path, TaxConfig(tax_year=2026, filing_status="mfj", state="CA"),
        )
        client.put(f"{API}/config/tax/years/2026", json={"ss_rate": "abc"})
        assert client.get(f"{API}/tax/estimate").status_code == 200

    def test_null_is_still_accepted_as_a_clear(self, client):
        assert client.put(
            f"{API}/config/tax/years/2026", json={"ss_wage_base": None},
        ).status_code == 200

    def test_a_valid_value_still_saves(self, client):
        assert client.put(
            f"{API}/config/tax/years/2026", json={"ss_wage_base": 200_000},
        ).status_code == 200

    def test_the_dead_legacy_bracket_keys_are_rejected(self, client):
        # load_tax no longer reads these columns, so accepting a write to them
        # returns 200 and changes nothing — worse than a 400.
        for key in ("federal_brackets", "ca_brackets",
                    "federal_standard_deduction", "ca_standard_deduction"):
            resp = client.put(f"{API}/config/tax/years/2026", json={key: 1})
            assert resp.status_code == 400, key
            assert "schedules" in resp.json()["error"], key


class TestTaxPatterns:
    @pytest.mark.parametrize("invalid", [
        [], None, "Income", [""], ["  "], [4], ["["],
        ["Income:Consulting "], [" Income:Consulting"], ["Income\x00"], ["a)|(b"],
        ["Income:Consulting|"], [".*"],
    ])
    @pytest.mark.parametrize("kind", ["se_income", "se_expense"])
    def test_invalid_patterns_leave_both_kinds_unchanged(self, ctx, client, invalid, kind):
        original = {"se_income": ["Income:Consulting"], "se_expense": ["Expenses:Business"]}
        config_store.replace_tax_patterns(ctx.db_path, original)
        response = client.put(f"{API}/config/tax/patterns", json={
            "se_income": ["Income:Other"], "se_expense": ["Expenses:Other"], kind: invalid,
        })
        assert response.status_code == 400
        assert kind in response.json()["error"]
        assert client.get(f"{API}/config/tax/patterns").json()["patterns"] == original

    def test_patterns_round_trip_and_change_estimate(self, ctx, client, monkeypatch):
        from datetime import date
        from istota.money import routes
        ledger = ctx.data_dir / "main.beancount"
        ledger.write_text('''2026-01-01 open Assets:Bank USD
2026-01-01 open Income:Consulting USD
2026-01-01 open Income:Interest USD
2026-01-01 open Expenses:Business USD
2026-09-10 * "Consulting"
  Income:Consulting -900 USD
  Assets:Bank 900 USD
2026-09-11 * "Interest"
  Income:Interest -100 USD
  Assets:Bank 100 USD
2026-09-12 * "Supplies"
  Expenses:Business 50 USD
  Assets:Bank -50 USD
2026-10-10 * "Consulting"
  Income:Consulting -500 USD
  Assets:Bank 500 USD
''')
        monkeypatch.setattr(routes, "_resolve_user_ledger", lambda *_: ledger)
        monkeypatch.setattr(routes, "_resolve_today", lambda *_: date(2026, 10, 30))
        original = {"se_income": ["Income"], "se_expense": ["Expenses:Business"]}
        assert client.put(f"{API}/config/tax/patterns", json=original).status_code == 200
        assert client.get(f"{API}/tax/estimate?year=2026&quarter=4").json()["se_income_ytd"] == 950
        changed = {**original, "se_income": ["Income:Consulting"]}
        assert client.put(f"{API}/config/tax/patterns", json=changed).status_code == 200
        assert client.get(f"{API}/config/tax/patterns").json()["patterns"] == changed
        assert client.get(f"{API}/tax/estimate?year=2026&quarter=4").json()["se_income_ytd"] == 850

    def test_quoted_pattern_is_data_in_the_ledger_query(self, ctx):
        from istota.money.core.tax import query_se_income
        ledger = ctx.data_dir / "main.beancount"
        ledger.write_text("2026-01-01 open Income:Consulting USD\n")
        config = TaxConfig(tax_year=2026, se_income_accounts=["Income:Consulting'"],
                           se_expense_accounts=["Expenses:Business"])
        assert query_se_income(ledger, config, 9) == 0

    def test_alternation_stays_anchored(self, ctx):
        from istota.money.core.tax import query_se_income
        ledger = ctx.data_dir / "main.beancount"
        ledger.write_text('''2026-01-01 open Assets:Bank USD
2026-01-01 open Assets:Interest-Bearing USD
2026-01-01 open Income:Consulting USD
2026-01-01 open Income:Interest USD
2026-03-10 * "Consulting"
  Income:Consulting -900 USD
  Assets:Bank 900 USD
2026-03-11 * "Interest"
  Income:Interest -100 USD
  Assets:Interest-Bearing 100 USD
2026-03-12 * "Deposit"
  Assets:Interest-Bearing 5000 USD
  Assets:Bank -5000 USD
''')
        pattern = "Income:Consulting|Interest"
        config_store.replace_tax_patterns(ctx.db_path, {"se_income": [pattern]})
        config = TaxConfig(tax_year=2026, se_income_accounts=[pattern], se_expense_accounts=[])
        assert query_se_income(ledger, config, 9) == 900

    def test_income_counts_when_no_expense_pattern_is_stored(self, ctx, client, monkeypatch):
        from datetime import date
        from istota.money import routes
        ledger = ctx.data_dir / "main.beancount"
        ledger.write_text('''2026-01-01 open Assets:Bank USD
2026-01-01 open Income:Consulting USD
2026-03-10 * "Consulting"
  Income:Consulting -900 USD
  Assets:Bank 900 USD
''')
        monkeypatch.setattr(routes, "_resolve_user_ledger", lambda *_: ledger)
        monkeypatch.setattr(routes, "_resolve_today", lambda *_: date(2026, 10, 30))
        config_store.save_tax(ctx.db_path, TaxConfig(tax_year=2026, se_expense_accounts=[]))
        config_store.add_tax_pattern(ctx.db_path, "se_income", "Income:Consulting")
        assert config_store.list_tax_patterns(ctx.db_path)["se_expense"] == []
        response = client.get(f"{API}/tax/estimate?year=2026&quarter=4")
        assert response.status_code == 200
        assert response.json()["se_income_ytd"] == 900


def _mixed_currency_ledger(ctx, extra: str) -> Path:
    ledger = ctx.data_dir / "main.beancount"
    ledger.write_text('''2026-01-01 open Assets:Bank
2026-01-01 open Income:ScheduleC
2026-01-01 open Expenses:Business
2026-02-01 * "Client"
  Income:ScheduleC -12345.67 USD
  Assets:Bank 12345.67 USD
2026-02-15 * "Supplies"
  Expenses:Business 500.00 USD
  Assets:Bank -500.00 USD
''' + extra)
    return ledger


SCHEDULE_C = TaxConfig(
    tax_year=2026,
    se_income_accounts=["Income:ScheduleC"],
    se_expense_accounts=["Expenses:Business"],
)

EUR_CLIENT = '''2026-02-10 * "EU client"
  Income:ScheduleC -1000.00 EUR
  Assets:Bank 1000.00 EUR
'''


class TestSeIncomeCurrency:
    """ISSUE-1041: each SE posting is counted in USD at the rate the ledger records for it."""

    def test_eur_income_converts_at_the_price_on_its_date(self, ctx):
        from istota.money.core.tax import query_se_income
        ledger = _mixed_currency_ledger(ctx, '''2026-01-01 price EUR 1.10 USD
2026-03-01 price EUR 1.20 USD
''' + EUR_CLIENT)
        assert query_se_income(ledger, SCHEDULE_C, 12) == pytest.approx(12345.67 + 1100 - 500)

    def test_a_posting_price_wins_over_the_price_directives(self, ctx):
        from istota.money.core.tax import query_se_income
        ledger = _mixed_currency_ledger(ctx, '''2026-01-01 price EUR 1.20 USD
2026-02-10 * "EU client"
  Income:ScheduleC -1000.00 EUR @ 1.08 USD
  Assets:Bank 1080.00 USD
''')
        assert query_se_income(ledger, SCHEDULE_C, 12) == pytest.approx(12345.67 + 1080 - 500)

    @pytest.mark.parametrize("prices", ["", "2026-01-01 price EUR 1.10 USD\n"])
    def test_a_usd_posting_priced_in_another_currency_counts_as_posted(self, ctx, prices):
        from istota.money.core.tax import query_se_income
        ledger = _mixed_currency_ledger(ctx, prices + '''2026-02-10 * "USD invoice booked at the home rate"
  Income:ScheduleC -1080.00 USD @ 0.925925 EUR
  Assets:Bank 1000.00 EUR
''')
        assert query_se_income(ledger, SCHEDULE_C, 12) == pytest.approx(12345.67 + 1080 - 500)

    @pytest.mark.parametrize("extra,kind", [
        (EUR_CLIENT, "income"),
        ("2026-03-01 price EUR 1.20 USD\n" + EUR_CLIENT, "income"),  # priced only later
        (EUR_CLIENT + '''2026-02-20 * "EU client refund"
  Income:ScheduleC 1000.00 EUR
  Assets:Bank -1000.00 EUR
''', "income"),  # nets to zero in EUR, but not in USD at each date's rate
        ('''2026-02-10 * "EU client priced in GBP"
  Income:ScheduleC -1000.00 EUR @ 0.85 GBP
  Assets:Bank 1000.00 EUR
''', "income"),  # a price, but none that reaches USD
        ('''2026-02-10 * "EU supplies"
  Expenses:Business 200.00 EUR
  Assets:Bank -200.00 EUR
''', "expenses"),
    ])
    def test_a_posting_with_no_usd_rate_is_refused(self, ctx, extra, kind):
        from istota.money.core.tax import UnconvertedCurrencyError, query_se_income
        ledger = _mixed_currency_ledger(ctx, extra)
        with pytest.raises(UnconvertedCurrencyError) as raised:
            query_se_income(ledger, SCHEDULE_C, 12)
        message = str(raised.value)
        assert "EUR" in message and "USD" in message and kind in message

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_the_estimate_shows_the_refusal_instead_of_a_zero(self, ctx, client, monkeypatch, method):
        from datetime import date
        from istota.money import routes
        ledger = _mixed_currency_ledger(ctx, EUR_CLIENT)
        monkeypatch.setattr(routes, "_resolve_user_ledger", lambda *_: ledger)
        monkeypatch.setattr(routes, "_resolve_today", lambda *_: date(2026, 10, 30))
        config_store.save_tax(ctx.db_path, SCHEDULE_C)
        url = f"{API}/tax/estimate?year=2026&quarter=4"
        response = client.get(url) if method == "get" else client.post(url, json={})
        assert response.status_code == 422
        body = response.json()
        assert body["status"] == "error"
        assert "EUR" in body["error"]


@pytest.mark.parametrize("today,months,through", [
    ("2026-10-30", 9, "2026-09-30"),
    ("2027-01-15", 12, "2026-12-31"),
])
@pytest.mark.parametrize("method", ["get", "post"])
def test_estimate_names_income_cutoff(ctx, client, monkeypatch, today, months, through, method):
    from datetime import date
    from istota.money import routes
    monkeypatch.setattr(routes, "_resolve_today", lambda *_: date.fromisoformat(today))
    config_store.save_tax(ctx.db_path, TaxConfig(tax_year=2026))
    url = f"{API}/tax/estimate?year=2026&quarter=4"
    response = client.get(url) if method == "get" else client.post(url, json={})
    assert response.status_code == 200
    body = response.json()
    assert body["annualization_months"] == months
    assert body["se_income_through"] == through
    assert body["annualization_period_months"] == 12


IN_PROGRESS_LEDGER = """2026-01-01 open Assets:Bank USD
2026-01-01 open Income:Consulting USD
2026-01-01 open Expenses:Business USD
2026-09-10 * "Consulting"
  Income:Consulting -900 USD
  Assets:Bank 900 USD
2026-10-10 * "Consulting"
  Income:Consulting -500 USD
  Assets:Bank 500 USD
2026-10-11 * "Supplies"
  Expenses:Business 50 USD
  Assets:Bank -50 USD
"""


def _estimate_on(ctx, monkeypatch, today):
    from datetime import date
    from istota.money import routes
    ledger = ctx.data_dir / "main.beancount"
    ledger.write_text(IN_PROGRESS_LEDGER)
    monkeypatch.setattr(routes, "_resolve_user_ledger", lambda *_: ledger)
    monkeypatch.setattr(routes, "_resolve_today", lambda *_: date.fromisoformat(today))
    config_store.save_tax(ctx.db_path, TaxConfig(
        tax_year=2026,
        se_income_accounts=["Income:Consulting"],
        se_expense_accounts=["Expenses:Business"],
    ))


@pytest.mark.parametrize("method", ["get", "post"])
def test_estimate_reports_the_month_left_out_of_the_projection(ctx, client, monkeypatch, method):
    _estimate_on(ctx, monkeypatch, "2026-10-30")
    url = f"{API}/tax/estimate?year=2026&quarter=4"
    response = client.get(url) if method == "get" else client.post(url, json={})
    body = response.json()
    assert body["se_income_ytd"] == 900
    assert body["se_income_in_progress"] == {"through": "2026-10-30", "amount": 450}


@pytest.mark.parametrize("today,quarter", [
    ("2026-11-05", 4),  # nothing posted in November
    ("2026-01-20", 1),  # the one-month floor already counts January
    ("2026-12-05", 1),  # a past quarter's span does not end before this month
    ("2027-01-15", 4),  # the year is over
])
def test_estimate_has_no_in_progress_line(ctx, client, monkeypatch, today, quarter):
    _estimate_on(ctx, monkeypatch, today)
    response = client.get(f"{API}/tax/estimate?year=2026&quarter={quarter}")
    assert response.status_code == 200
    assert response.json()["se_income_in_progress"] is None


def test_a_failed_in_progress_query_leaves_the_estimate(ctx, client, monkeypatch):
    from istota.money.core import tax
    real = tax.query_se_income

    def fail_for_the_month(ledger_path, config, through_month, from_month=1):
        if from_month > 1:
            raise ValueError("bean-query failed")
        return real(ledger_path, config, through_month)

    _estimate_on(ctx, monkeypatch, "2026-10-30")
    monkeypatch.setattr(tax, "query_se_income", fail_for_the_month)
    body = client.get(f"{API}/tax/estimate?year=2026&quarter=4").json()
    assert body["se_income_ytd"] == 900
    assert body["se_income_in_progress"] is None


class TestPriorYearStateAgiThroughTheRoutes:
    """The prior-year state AGI follows the federal one's path through the routes."""

    JSON_HEADERS = {"Content-Type": "application/json"}

    def _get(self, client):
        return client.get(f"{API}/config/tax").json()["tax"]["prior_year_state_agi"]

    def test_round_trips_and_clears(self, client):
        assert self._get(client) is None
        assert client.put(
            f"{API}/config/tax", json={"prior_year_state_agi": 0},
        ).status_code == 200
        assert self._get(client) == 0
        assert client.put(
            f"{API}/config/tax", json={"prior_year_state_agi": None},
        ).status_code == 200
        assert self._get(client) is None

    def test_a_negative_is_accepted(self, client):
        assert client.put(
            f"{API}/config/tax", json={"prior_year_state_agi": -8_000},
        ).status_code == 200
        assert self._get(client) == -8_000

    def test_clearing_it_leaves_the_federal_agi(self, client):
        client.put(f"{API}/config/tax", json={
            "prior_year_agi": 210_000, "prior_year_state_agi": 205_000,
        })
        client.put(f"{API}/config/tax", json={"prior_year_state_agi": None})
        tax = client.get(f"{API}/config/tax").json()["tax"]
        assert tax["prior_year_state_agi"] is None
        assert tax["prior_year_agi"] == 210_000

    @pytest.mark.parametrize("literal", ["Infinity", "NaN", '"100"', "true"])
    def test_a_non_number_is_refused(self, ctx, client, literal):
        config_store.save_tax(ctx.db_path, TaxConfig(tax_year=2026))
        resp = client.put(
            f"{API}/config/tax",
            content='{"prior_year_state_agi": %s}' % literal,
            headers=self.JSON_HEADERS,
        )
        assert resp.status_code == 400
        assert "prior_year_state_agi" in resp.json()["error"]
        assert self._get(client) is None

    def test_the_estimate_runs_with_it_set(self, ctx, client):
        config_store.save_tax(ctx.db_path, TaxConfig(
            tax_year=2026, state="CA", you=EarnerInputs(wages=100_000),
            prior_year_state_tax=5_000, prior_year_state_agi=160_000,
        ))
        resp = client.get(f"{API}/tax/estimate?quarter=1&year=2026")
        assert resp.status_code == 200


class TestPriorYearAgiThroughTheRoutes:
    """The prior-year AGI is set in settings and decides the safe harbor (#1044)."""

    JSON_HEADERS = {"Content-Type": "application/json"}

    def test_round_trips_and_clears(self, client):
        assert client.get(f"{API}/config/tax").json()["tax"]["prior_year_agi"] is None
        assert client.put(
            f"{API}/config/tax", json={"prior_year_agi": 0},
        ).status_code == 200
        assert client.get(f"{API}/config/tax").json()["tax"]["prior_year_agi"] == 0
        client.put(f"{API}/config/tax", json={"prior_year_agi": None})
        assert client.get(f"{API}/config/tax").json()["tax"]["prior_year_agi"] is None

    @pytest.mark.parametrize("key", [
        "prior_year_agi", "prior_year_federal_tax", "federal_estimated_paid",
    ])
    @pytest.mark.parametrize("literal", ["Infinity", "NaN", '"100"', "true"])
    def test_a_non_number_is_refused(self, ctx, client, key, literal):
        config_store.save_tax(ctx.db_path, TaxConfig(tax_year=2026))
        resp = client.put(
            f"{API}/config/tax",
            content='{"%s": %s}' % (key, literal),
            headers=self.JSON_HEADERS,
        )
        assert resp.status_code == 400
        assert key in resp.json()["error"]
        assert client.get(f"{API}/tax/estimate").status_code == 200

    def test_recalculate_refuses_a_non_number_it_would_save(self, ctx, client):
        config_store.save_tax(ctx.db_path, TaxConfig(tax_year=2026))
        resp = client.post(
            f"{API}/tax/estimate",
            content='{"spouse": {"wages": Infinity}}',
            headers=self.JSON_HEADERS,
        )
        assert resp.status_code == 400
        assert client.get(f"{API}/tax/estimate").status_code == 200

    def test_an_int_too_big_for_a_float_is_a_400(self, ctx, client):
        resp = client.put(
            f"{API}/config/tax",
            content='{"prior_year_agi": 1%s}' % ("0" * 400),
            headers=self.JSON_HEADERS,
        )
        assert resp.status_code == 400

    def _estimate(self, ctx, client, prior_year_agi):
        # Wages high enough that 90% of this year's tax is above the prior-year
        # figure, so the prior-year side of the required annual payment holds.
        cfg = TaxConfig(
            tax_year=2026, filing_status="single", you=EarnerInputs(wages=400_000),
            prior_year_federal_tax=60_000, prior_year_agi=prior_year_agi,
        )
        config_store.save_tax(ctx.db_path, cfg)
        return client.get(f"{API}/tax/estimate?quarter=4&year=2026").json()

    def test_the_estimate_keys_on_it(self, ctx, client):
        body = self._estimate(ctx, client, 300_000)
        assert body["safe_harbor_multiplier"] == 1.10
        assert body["prior_year_agi"] == 300_000
        assert body["federal_required_remaining"] == pytest.approx(66_000)
        rap = body["federal_required_annual_payment"]
        assert rap["basis"] == "prior_year"
        assert rap["amount"] == pytest.approx(66_000)

    def test_the_estimate_names_the_current_year_side_when_smaller(self, ctx, client):
        # #1073: with this year's tax far below last year's, the payment is
        # 90% of this year's tax, and the response says so. The route
        # annualizes the wages from the period's months, so they are kept small.
        cfg = TaxConfig(
            tax_year=2026, filing_status="single", you=EarnerInputs(wages=10_000),
            prior_year_federal_tax=60_000, prior_year_agi=300_000,
        )
        config_store.save_tax(ctx.db_path, cfg)
        body = client.get(f"{API}/tax/estimate?quarter=1&year=2026").json()
        rap = body["federal_required_annual_payment"]
        assert rap["basis"] == "current_year"
        assert rap["prior_year"] == pytest.approx(66_000)
        assert rap["amount"] > 0
        assert rap["amount"] == pytest.approx(0.90 * body["federal_total_liability"])
        assert body["federal_quarterly_amount"] == pytest.approx(rap["amount"] / 4, abs=0.01)

    def test_unset_is_reported_so_the_page_can_say_so(self, ctx, client):
        body = self._estimate(ctx, client, None)
        assert body["prior_year_agi"] is None
        assert body["safe_harbor_multiplier"] == 1.10

    def test_recalculate_keys_on_it_too(self, ctx, client):
        self._estimate(ctx, client, 100_000)
        body = client.post(
            f"{API}/tax/estimate",
            json={"quarter": 4, "year": 2026, "federal_estimated_paid": 45_000},
        ).json()
        assert body["safe_harbor_multiplier"] == 1.00
        assert body["federal_quarterly_amount"] == pytest.approx(15_000)
        # What is still required is after the estimated payments (#1045).
        assert body["federal_required_remaining"] == pytest.approx(15_000)


def _tax_settings(ctx) -> dict:
    import sqlite3

    with sqlite3.connect(ctx.db_path) as conn:
        return dict(conn.execute("SELECT key, value FROM tax_settings").fetchall())


def _ledger_with_se_income(ctx, monkeypatch, amount=900):
    """A ledger with ``amount`` of consulting income in September 2026."""
    from datetime import date

    from istota.money import routes

    ledger = ctx.data_dir / "main.beancount"
    ledger.write_text(f'''2026-01-01 open Assets:Bank USD
2026-01-01 open Income:Consulting USD
2026-09-10 * "Consulting"
  Income:Consulting -{amount} USD
  Assets:Bank {amount} USD
''')
    monkeypatch.setattr(routes, "_resolve_user_ledger", lambda *_: ledger)
    monkeypatch.setattr(routes, "_resolve_today", lambda *_: date(2026, 10, 30))


class TestNoMethodToggle:
    """The estimate has one method, and the page's old `tax_inputs` row with
    its `method` is gone: a leftover is not read, and a posted one refused.

    Wages of 400,000 against a 60,000 prior-year tax put the required annual
    payment well under this year's liability, so the two due figures differ.
    """

    def _config(self, ctx):
        config_store.save_tax(ctx.db_path, TaxConfig(
            tax_year=2026, filing_status="single", you=EarnerInputs(wages=400_000),
            prior_year_federal_tax=60_000, prior_year_agi=100_000,
            federal_estimated_paid=10_000,
        ))

    def test_a_leftover_tax_inputs_row_is_not_read(self, ctx, client):
        import json
        import sqlite3

        self._config(ctx)
        plain = client.get(f"{API}/tax/estimate?quarter=4&year=2026").json()
        with sqlite3.connect(ctx.db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS kv_store (key TEXT PRIMARY KEY, "
                "value TEXT NOT NULL, updated_at TEXT DEFAULT (datetime('now')))"
            )
            conn.execute(
                "INSERT INTO kv_store(key, value) VALUES ('tax_inputs', ?)",
                (json.dumps({
                    "w2_income": 5, "federal_estimated_paid": 0,
                    "method": "safe_harbor",
                }),),
            )
        stale = client.get(f"{API}/tax/estimate?quarter=4&year=2026").json()

        assert stale == plain
        assert "method" not in stale
        assert stale["federal_net_due"] == pytest.approx(
            stale["federal_total_liability"] - 10_000,
        )
        assert stale["federal_required_remaining"] == pytest.approx(60_000 - 10_000)

    def test_recalculate_refuses_a_method(self, ctx, client):
        self._config(ctx)
        before = _tax_settings(ctx)
        resp = client.post(
            f"{API}/tax/estimate",
            json={"method": "safe_harbor", "quarter": 4, "year": 2026},
        )
        assert resp.status_code == 400
        assert "method" in resp.json()["error"]
        assert _tax_settings(ctx) == before


class TestEstimateInputs:
    """Both estimate routes read the one store and answer with what it holds."""

    def _config(self, ctx, status="mfj", **kwargs):
        config_store.save_tax(ctx.db_path, TaxConfig(
            tax_year=2026, filing_status=status,
            se_income_accounts=["Income:Consulting"],
            se_expense_accounts=["Expenses:Business"],
            **kwargs,
        ))

    def test_get_carries_earners_and_the_stored_inputs(self, ctx, client):
        self._config(
            ctx,
            you=EarnerInputs(wages=40_000, ss_wages=35_000, w2_months=9),
            spouse=EarnerInputs(wages=100_000, se_income_ytd=2_000),
            federal_estimated_paid=1_500, state_estimated_paid=300,
        )
        body = client.get(f"{API}/tax/estimate?quarter=4&year=2026").json()
        assert body["inputs"] == {
            "you": {
                "wages": 40_000, "ss_wages": 35_000, "federal_withholding": 0,
                "state_withholding": 0, "w2_months": 9,
            },
            "spouse": {
                "wages": 100_000, "ss_wages": None, "federal_withholding": 0,
                "state_withholding": 0, "w2_months": 12, "se_income_ytd": 2_000,
            },
            "federal_estimated_paid": 1_500,
            "state_estimated_paid": 300,
        }
        assert body["earners"]["you"]["wages_annualized"] >= 40_000
        assert body["earners"]["spouse"]["wages_annualized"] >= 100_000
        assert "se_ss_wages" not in body

    def test_post_writes_through_and_a_get_reflects_it(self, ctx, client):
        self._config(ctx, you=EarnerInputs(wages=40_000))
        patterns = client.get(f"{API}/config/tax/patterns").json()["patterns"]
        posted = client.post(f"{API}/tax/estimate", json={
            "quarter": 4, "year": 2026,
            "spouse": {"wages": 100_000, "federal_withholding": 9_000, "w2_months": 8},
            "federal_estimated_paid": 2_000,
        })
        assert posted.status_code == 200
        body = posted.json()
        assert body["inputs"]["spouse"]["wages"] == 100_000
        assert body["inputs"]["spouse"]["w2_months"] == 8
        assert body["inputs"]["you"]["wages"] == 40_000
        assert body["earners"]["spouse"]["w2_months"] == 8
        assert body["federal_estimated_paid"] == 2_000

        cfg = config_store.load_tax(ctx.db_path)
        assert cfg.spouse.wages == 100_000
        assert cfg.spouse.federal_withholding == 9_000
        assert cfg.you.wages == 40_000
        assert cfg.federal_estimated_paid == 2_000
        assert client.get(f"{API}/config/tax/patterns").json()["patterns"] == patterns

        get = client.get(f"{API}/tax/estimate?quarter=4&year=2026").json()
        assert get["inputs"] == body["inputs"]
        assert get["earners"] == body["earners"]

    @pytest.mark.parametrize("field, value", [("quarter", 5), ("quarter", 0), ("year", 10_000)])
    def test_post_refuses_an_out_of_range_period_before_writing(self, ctx, client, field, value):
        self._config(ctx, you=EarnerInputs(wages=40_000))
        resp = client.post(f"{API}/tax/estimate", json={
            field: value, "you": {"wages": 1},
        })
        assert resp.status_code == 400
        assert field in resp.json()["error"]
        assert config_store.load_tax(ctx.db_path).you.wages == 40_000

    def test_get_refuses_an_out_of_range_quarter(self, ctx, client):
        self._config(ctx)
        assert client.get(f"{API}/tax/estimate?quarter=5").status_code == 422

    def test_post_leaves_the_other_earner_alone(self, ctx, client):
        self._config(
            ctx, you=EarnerInputs(wages=40_000),
            spouse=EarnerInputs(wages=100_000, se_income_ytd=2_000),
        )
        resp = client.post(f"{API}/tax/estimate", json={"you": {"ss_wages": 0}})
        assert resp.status_code == 200
        cfg = config_store.load_tax(ctx.db_path)
        assert cfg.you.ss_wages == 0 and cfg.you.wages == 40_000
        assert cfg.spouse == EarnerInputs(wages=100_000, se_income_ytd=2_000)

    def test_the_ledger_is_yours_and_the_spouses_se_income_is_entered(
        self, ctx, client, monkeypatch,
    ):
        _ledger_with_se_income(ctx, monkeypatch)
        self._config(ctx, spouse=EarnerInputs(se_income_ytd=2_000))
        body = client.get(f"{API}/tax/estimate?quarter=4&year=2026").json()
        assert body["earners"]["you"]["se_income_ytd"] == 900
        assert body["earners"]["spouse"]["se_income_ytd"] == 2_000
        assert body["se_income_ytd"] == 2_900
        assert "se_income_ytd" not in body["inputs"]["you"]

    def test_off_a_joint_return_the_spouse_is_kept_but_not_counted(
        self, ctx, client, monkeypatch,
    ):
        _ledger_with_se_income(ctx, monkeypatch)
        self._config(ctx, "single", spouse=EarnerInputs(wages=100_000, se_income_ytd=2_000))
        body = client.get(f"{API}/tax/estimate?quarter=4&year=2026").json()
        assert body["earners"]["spouse"] is None
        assert body["earners"]["you"]["se_income_ytd"] == 900
        assert body["se_income_ytd"] == 900
        assert body["inputs"]["spouse"]["wages"] == 100_000
        assert body["inputs"]["spouse"]["se_income_ytd"] == 2_000

    def test_post_answers_with_the_ledger_on_you_too(self, ctx, client, monkeypatch):
        _ledger_with_se_income(ctx, monkeypatch)
        self._config(ctx)
        body = client.post(f"{API}/tax/estimate", json={
            "quarter": 4, "year": 2026, "spouse": {"se_income_ytd": -500},
        }).json()
        assert body["earners"]["you"]["se_income_ytd"] == 900
        assert body["earners"]["spouse"]["se_income_ytd"] == -500
        assert body["earners"]["spouse"]["se_tax"] == 0

    @pytest.mark.parametrize("payload, named", [
        ({"w2_income": 50_000}, "w2_income"),
        ({"w2_federal_withholding": 1}, "w2_federal_withholding"),
        ({"w2_months": 6}, "w2_months"),
        ({"you": {"se_income_ytd": 1_000}}, "se_income_ytd"),
        ({"spouse": {"bonus": 1}}, "bonus"),
        ({"spouse": {"w2_months": 13}}, "spouse.w2_months"),
        ({"spouse": {"w2_months": 6.5}}, "spouse.w2_months"),
        ({"you": {"ss_wages": -1}}, "you.ss_wages"),
        ({"spouse": {"wages": "lots"}}, "spouse.wages"),
        ({"you": 5}, "you"),
        ({"federal_estimated_paid": "1"}, "federal_estimated_paid"),
    ])
    def test_post_refuses_and_writes_nothing(self, ctx, client, payload, named):
        self._config(ctx, you=EarnerInputs(wages=40_000))
        before = _tax_settings(ctx)
        resp = client.post(f"{API}/tax/estimate", json={
            "quarter": 4, "year": 2026, "federal_estimated_paid": 1, **payload,
        })
        assert resp.status_code == 400
        assert resp.json()["status"] == "error"
        assert named in resp.json()["error"]
        assert _tax_settings(ctx) == before

    def test_post_refuses_a_body_that_is_not_an_object(self, ctx, client):
        self._config(ctx)
        resp = client.post(f"{API}/tax/estimate", json=[1, 2])
        assert resp.status_code == 400


class TestConfigTaxEarners:
    """`GET` / `PUT /config/tax` carry each spouse's inputs as `you` / `spouse`."""

    def test_round_trip(self, ctx, client):
        resp = client.put(f"{API}/config/tax", json={
            "you": {"wages": 90_000, "ss_wages": 80_000, "w2_months": 10},
            "spouse": {"wages": 50_000, "se_income_ytd": -500},
        })
        assert resp.status_code == 200
        tax = client.get(f"{API}/config/tax").json()["tax"]
        assert tax["you"] == {
            "wages": 90_000, "ss_wages": 80_000, "federal_withholding": 0,
            "state_withholding": 0, "w2_months": 10,
        }
        assert tax["spouse"]["wages"] == 50_000
        assert tax["spouse"]["se_income_ytd"] == -500
        assert tax["spouse"]["ss_wages"] is None
        assert "w2_income" not in tax

    def test_put_merges_field_by_field(self, ctx, client):
        client.put(f"{API}/config/tax", json={
            "you": {"wages": 90_000, "ss_wages": 0}, "spouse": {"wages": 50_000},
        })
        client.put(f"{API}/config/tax", json={"you": {"federal_withholding": 7_000}})
        cfg = config_store.load_tax(ctx.db_path)
        assert cfg.you == EarnerInputs(wages=90_000, ss_wages=0, federal_withholding=7_000)
        assert cfg.spouse.wages == 50_000

    def test_put_keeps_the_patterns(self, ctx, client):
        original = {"se_income": ["Income:Consulting"], "se_expense": ["Expenses:Business"]}
        client.put(f"{API}/config/tax/patterns", json=original)
        client.put(f"{API}/config/tax", json={"spouse": {"wages": 1}})
        assert client.get(f"{API}/config/tax/patterns").json()["patterns"] == original

    @pytest.mark.parametrize("content, named", [
        ('{"w2_income": 90000}', "w2_income"),
        ('{"w2_state_withholding": 1}', "w2_state_withholding"),
        ('{"you": {"se_income_ytd": 1}}', "se_income_ytd"),
        ('{"spouse": {"w2_months": 0}}', "spouse.w2_months"),
        ('{"spouse": {"wages": Infinity}}', "spouse.wages"),
        ('{"spouse": [1]}', "spouse"),
    ])
    def test_put_refuses_and_writes_nothing(self, ctx, client, content, named):
        client.put(f"{API}/config/tax", json={"you": {"wages": 90_000}})
        before = _tax_settings(ctx)
        resp = client.put(
            f"{API}/config/tax", content=content,
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400
        assert named in resp.json()["error"]
        assert _tax_settings(ctx) == before


_LOSS_LEDGER = '''2026-01-01 open Assets:Bank USD
2026-01-01 open Income:Consulting USD
2026-01-01 open Expenses:Business USD
2026-03-10 * "Consulting"
  Income:Consulting -5000 USD
  Assets:Bank 5000 USD
2026-03-11 * "Equipment"
  Expenses:Business 25000 USD
  Assets:Bank -25000 USD
'''


class TestYourOwnBusinessLoss:
    """ISSUE-1172: a loss on your ledger reaches AGI, as a spouse's typed loss does."""

    def test_query_returns_the_signed_net(self, ctx):
        from istota.money.core.tax import query_se_income
        ledger = ctx.data_dir / "main.beancount"
        ledger.write_text(_LOSS_LEDGER)
        config = TaxConfig(
            tax_year=2026,
            se_income_accounts=["Income:Consulting"],
            se_expense_accounts=["Expenses:Business"],
        )
        assert query_se_income(ledger, config, 12) == pytest.approx(-20_000)

    def test_an_expense_refund_adds_to_the_net(self, ctx):
        # A refund larger than the spending leaves the expense account in
        # credit, which lowers expenses rather than raising them.
        from istota.money.core.tax import query_se_income
        ledger = ctx.data_dir / "main.beancount"
        ledger.write_text('''2026-01-01 open Assets:Bank USD
2026-01-01 open Income:Consulting USD
2026-01-01 open Expenses:Business USD
2026-03-10 * "Consulting"
  Income:Consulting -1000 USD
  Assets:Bank 1000 USD
2026-03-11 * "Refund of last year's equipment"
  Expenses:Business -200 USD
  Assets:Bank 200 USD
''')
        config = TaxConfig(
            tax_year=2026,
            se_income_accounts=["Income:Consulting"],
            se_expense_accounts=["Expenses:Business"],
        )
        assert query_se_income(ledger, config, 12) == pytest.approx(1_200)

    def test_your_business_loss_reduces_agi_like_a_spouses(self, ctx, client, monkeypatch):
        from datetime import date
        from istota.money import routes
        ledger = ctx.data_dir / "main.beancount"
        ledger.write_text(_LOSS_LEDGER)
        monkeypatch.setattr(routes, "_resolve_user_ledger", lambda *_: ledger)
        monkeypatch.setattr(routes, "_resolve_today", lambda *_: date(2027, 1, 10))
        config_store.save_tax(ctx.db_path, TaxConfig(
            tax_year=2026, filing_status="mfj",
            spouse=EarnerInputs(wages=150_000),
            se_income_accounts=["Income:Consulting"],
            se_expense_accounts=["Expenses:Business"],
        ))
        body = client.get(f"{API}/tax/estimate?quarter=4&year=2026").json()
        assert body["earners"]["you"]["se_income_annualized"] == pytest.approx(-20_000)
        assert body["earners"]["you"]["se_tax"] == 0
        assert body["federal_agi"] == pytest.approx(130_000)

    def test_your_loss_is_annualized_before_q4(self, ctx, client, monkeypatch):
        # ISSUE-1258: Form 2210 Schedule AI annualizes a loss like a profit.
        from datetime import date
        from istota.money import routes
        ledger = ctx.data_dir / "main.beancount"
        ledger.write_text(_LOSS_LEDGER)
        monkeypatch.setattr(routes, "_resolve_user_ledger", lambda *_: ledger)
        monkeypatch.setattr(routes, "_resolve_today", lambda *_: date(2026, 4, 10))
        config_store.save_tax(ctx.db_path, TaxConfig(
            tax_year=2026, filing_status="mfj",
            spouse=EarnerInputs(wages=150_000),
            se_income_accounts=["Income:Consulting"],
            se_expense_accounts=["Expenses:Business"],
        ))
        body = client.get(f"{API}/tax/estimate?quarter=1&year=2026").json()
        assert body["annualization_months"] == 3
        you = body["earners"]["you"]
        assert you["se_income_ytd"] == pytest.approx(-20_000)
        assert you["se_income_annualized"] == pytest.approx(-80_000)
        spouse_wages = body["earners"]["spouse"]["wages_annualized"]
        assert body["federal_agi"] == pytest.approx(spouse_wages - 80_000)
