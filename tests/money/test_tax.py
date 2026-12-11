"""Tests for money.core.tax module."""

import copy
import json
from datetime import date

import pytest

from istota.money.core import tax, tax_data
from istota.money.core.tax import (
    annualization_months,
    annualized_installments,
    applicable_percentages,
    apply_brackets,
    compute_state_tax,
    compute_federal_tax,
    federal_rates,
    compute_se_tax,
    estimate_quarterly_tax,
    parse_tax_config,
    payment_quarter_from_date,
    se_net_earnings,
    ANNUALIZATION_PERIOD_END_MONTH,
)
from istota.money.core.models import EarnerInputs, TaxConfig


def _earner(se=0, wages=0, *, ss=None, fed_wh=0, state_wh=0, months=12):
    """One spouse's year-to-date figures: SE income, W-2 box 1, box 3 and so on."""
    return EarnerInputs(
        wages=wages, ss_wages=ss, federal_withholding=fed_wh,
        state_withholding=state_wh, w2_months=months, se_income_ytd=se,
    )


class TestComputeSeTax:
    """SE tax = 92.35% of net SE income * 15.3% (SS 12.4% + Medicare 2.9%).
    SS portion capped at wage base minus W-2 wages."""

    def test_zero_income(self):
        se_tax, half_se = compute_se_tax(0)
        assert se_tax == 0
        assert half_se == 0

    def test_negative_income(self):
        se_tax, half_se = compute_se_tax(-5000)
        assert se_tax == 0
        assert half_se == 0

    def test_basic_se_income(self):
        # $100,000 SE income
        # Taxable SE = 100000 * 0.9235 = 92350
        # SS portion = 92350 * 0.124 = 11451.40
        # Medicare = 92350 * 0.029 = 2678.15
        # Total SE tax = 14129.55
        # Half SE = 7064.775
        se_tax, half_se = compute_se_tax(100_000, year=2025)
        assert round(se_tax, 2) == 14129.55
        assert round(half_se, 2) == 7064.77

    def test_above_ss_wage_base(self):
        # $250,000 SE income, no W-2, 2025 wage base = 176,100
        # Taxable SE = 250000 * 0.9235 = 230875
        # SS portion = min(230875, 176100) * 0.124 = 176100 * 0.124 = 21836.40
        # Medicare = 230875 * 0.029 = 6695.375
        # Total SE tax = 28531.775
        se_tax, half_se = compute_se_tax(250_000, year=2025)
        assert round(se_tax, 2) == 28531.78
        assert round(half_se, 2) == 14265.89

    def test_above_ss_wage_base_se_only(self):
        # $250,000 SE income but SS capped at wage base
        # Already tested in test_above_ss_wage_base; this confirms
        # that SE tax uses the SE person's own income only (no spouse W-2)
        se_tax, _ = compute_se_tax(100_000, year=2025)
        # Full SS applies: 92350 * 0.124 + 92350 * 0.029
        assert round(se_tax, 2) == 14129.55


class TestSeTaxFloor:
    """Net earnings from self-employment under $400 owe no SE tax.

    26 U.S.C. §1402(b)(2); Schedule SE (2026) line 4c: "If less than $400,
    stop; you don't owe self-employment tax." Net earnings are line 4a, net
    profit × 92.35%, so the floor sits at about $433.14 of net profit.
    """

    def test_net_earnings_just_under_400_owe_nothing(self):
        # 433 × 0.9235 = 399.88. The estimate charged 61.18.
        assert compute_se_tax(433, year=2026) == (0.0, 0.0)

    def test_net_profit_of_400_owes_nothing(self):
        # 400 × 0.9235 = 369.40. The estimate charged 56.52.
        assert compute_se_tax(400, year=2026) == (0.0, 0.0)

    def test_net_earnings_of_400_or_more_owe_the_full_tax(self):
        # 434 × 0.9235 = 400.799, over the floor, taxed on the whole amount:
        # 400.799 × 15.3% = 61.32.
        se_tax, half_se = compute_se_tax(434, year=2026)
        assert round(se_tax, 2) == 61.32
        assert round(half_se, 2) == 30.66

    def test_net_earnings_of_exactly_400_are_taxed(self):
        # The floor is strict: "less than $400". A fraction of 0.5 makes the
        # earnings exactly 400.0 in floating point: 400 × 15.3% = 61.20.
        config = TaxConfig(se_taxable_fraction=0.5)
        assert se_net_earnings(800, config) == 400.0
        se_tax, _ = compute_se_tax(800, config=config, year=2026)
        assert round(se_tax, 2) == 61.20

    def test_the_estimate_carries_no_se_income_into_additional_medicare(self):
        # Below the floor there is no self-employment income at all
        # (§1402(b)(2) excludes it from the term), so the 0.9% Additional
        # Medicare Tax is on the wages alone: (300,000 - 250,000) × 0.9%.
        r = estimate_quarterly_tax(
            you=_earner(se=433), spouse=_earner(wages=300_000),
            federal_estimated_paid=0,
            state_estimated_paid=0, filing_status="mfj", tax_year=2026,
            current_quarter=4, income_months=12,
        )
        assert r.se_tax == 0
        assert r.half_se_deduction == 0
        assert round(r.additional_medicare_tax, 2) == 450.00


class TestOwnWagesReduceSocialSecurityBase:
    """A filer's own W-2 wages use up the Social Security wage base first.

    Schedule SE (2026) lines 7 to 10: line 9 is the wage base ($184,500) less
    the filer's Social Security wages, floored at zero, and the 12.4% applies
    to the smaller of line 6 and line 9. 26 U.S.C. §1402(b)(1) says the same.
    Only the SE earner's own wages count; a spouse's W-2 leaves the base alone.
    """

    def _estimate(self, status, *, you, spouse=None):
        return estimate_quarterly_tax(
            you=you, spouse=spouse, federal_estimated_paid=0,
            state_estimated_paid=0, filing_status=status, tax_year=2026,
            current_quarter=4, income_months=12,
        )

    def test_single_wages_at_the_wage_base_leave_medicare_only(self):
        # Line 9 = 184,500 - 184,500 = 0, so SE tax is line 11 alone:
        # 92,350 × 2.9% = 2,678.15. The estimate charged 14,129.55.
        r = self._estimate("single", you=_earner(se=100_000, wages=184_500))
        assert round(r.se_tax, 2) == 2678.15
        assert r.half_se_deduction == r.se_tax / 2
        assert r.earners["you"]["ss_wages_annualized"] == 184_500
        assert r.earners["you"]["ss_wage_base_left"] == 0

    def test_single_wages_below_the_base_cap_the_social_security_part(self):
        # Line 9 = 184,500 - 150,000 = 34,500, smaller than line 6 (92,350).
        # Line 10 = 34,500 × 12.4% = 4,278.00; line 11 = 2,678.15.
        r = self._estimate("single", you=_earner(se=100_000, wages=150_000))
        assert round(r.se_tax, 2) == 6956.15

    def test_a_spouses_wages_leave_your_base_alone(self):
        # The W-2 is the spouse's, so the full 15.3% on your SE income.
        r = self._estimate(
            "mfj", you=_earner(se=100_000), spouse=_earner(wages=184_500),
        )
        assert round(r.se_tax, 2) == 14129.55
        assert r.earners["you"]["ss_wages_annualized"] == 0
        assert r.earners["you"]["ss_wage_base_left"] == 184_500

    def test_your_own_wages_on_a_joint_return_use_up_your_base(self):
        # The same household with the W-2 on you: Medicare only, as single.
        r = self._estimate("mfj", you=_earner(se=100_000, wages=184_500))
        assert round(r.se_tax, 2) == 2678.15

    def test_your_own_box_3_reduces_the_base(self):
        # Box 1 of 120,000 after deferrals, box 3 of 150,000: line 8a is box 3,
        # so 34,500 of base is left, as in the case above.
        r = self._estimate(
            "mfj", you=_earner(se=100_000, wages=120_000, ss=150_000),
        )
        assert round(r.se_tax, 2) == 6956.15
        assert r.earners["you"]["ss_wage_base_left"] == 34_500
        # Box 3 is still not income: AGI counts box 1.
        assert r.w2_income_annualized == 120_000

    def test_box_3_unset_is_box_1(self):
        unset = self._estimate("single", you=_earner(se=100_000, wages=150_000))
        same = self._estimate(
            "single", you=_earner(se=100_000, wages=150_000, ss=150_000),
        )
        assert unset.se_tax == same.se_tax
        assert unset.earners["you"] == same.earners["you"]

    def test_box_3_of_zero_leaves_the_whole_base(self):
        # A W-2 exempt from Social Security: wages, no Social Security wages.
        r = self._estimate("single", you=_earner(se=100_000, wages=150_000, ss=0))
        assert round(r.se_tax, 2) == 14129.55
        assert r.earners["you"]["ss_wage_base_left"] == 184_500

    def test_box_3_over_the_base_leaves_medicare_only(self):
        r = self._estimate("single", you=_earner(se=100_000, wages=150_000, ss=200_000))
        assert round(r.se_tax, 2) == 2678.15
        assert r.earners["you"]["ss_wage_base_left"] == 0

    def test_compute_se_tax_takes_the_wages(self):
        se_tax, _ = compute_se_tax(100_000, year=2026, w2_ss_wages=150_000)
        assert round(se_tax, 2) == 6956.15
        # Wages over the base floor line 9 at zero rather than going negative.
        se_tax, _ = compute_se_tax(100_000, year=2026, w2_ss_wages=300_000)
        assert round(se_tax, 2) == 2678.15


_PARITY_COMMON = dict(tax_year=2026, enable_qbi=True)

# Three invented households and the estimate the one-W-2 code gave for each,
# recorded before the estimate took one set of figures per spouse. The figures
# are the ones a migrated config has to keep producing.
_PARITY = {
    "mfj_w2_and_se": (
        dict(
            se_income_ytd=60_000, w2_income=90_000, w2_federal_withholding=12_000,
            w2_state_withholding=4_000, federal_estimated_paid=5_000,
            state_estimated_paid=1_000, filing_status="mfj",
            prior_year_federal_tax=30_000, prior_year_state_tax=8_000,
            prior_year_agi=200_000, current_quarter=3, w2_months=12,
            income_months=8, state="CA",
        ),
        {
            "se_income_annualized": 90000.0,
            "w2_income_annualized": 135000.0,
            "se_tax": 12716.6,
            "half_se_deduction": 6358.3,
            "additional_medicare_tax": 0.0,
            "federal_agi": 218641.7,
            "qbi_deduction": 16728.34,
            "federal_taxable_income": 169713.36,
            "federal_tax": 26760.94,
            "federal_total_liability": 39477.53,
            "state_agi": 218641.7,
            "state_tax": 12149.64,
            "federal_withholding": 18000.0,
            "state_withholding": 6000.0,
            "federal_quarterly_amount": 6250.0,
            "state_quarterly_amount": 960.0,
            "federal_net_due": 16477.53,
            "state_net_due": 5149.64,
            "federal_required_remaining": 10000.0,
            "state_required_remaining": 1800.0,
        },
    ),
    "single_w2_and_se": (
        dict(
            se_income_ytd=40_000, w2_income=70_000, w2_federal_withholding=9_000,
            w2_state_withholding=3_000, federal_estimated_paid=2_000,
            state_estimated_paid=0, filing_status="single",
            current_quarter=2, w2_months=10, income_months=5, state="CO",
        ),
        {
            "se_income_annualized": 96000.0,
            "w2_income_annualized": 140000.0,
            "se_tax": 8089.02,
            "half_se_deduction": 4044.51,
            "additional_medicare_tax": 257.9,
            "federal_agi": 231955.49,
            "qbi_deduction": 14932.23,
            "federal_taxable_income": 200923.26,
            "federal_tax": 40819.58,
            "federal_total_liability": 49166.51,
            "state_agi": 200923.26,
            "state_tax": 8840.62,
            "federal_withholding": 18000.0,
            "state_withholding": 6000.0,
            "federal_quarterly_amount": 11124.93,
            "state_quarterly_amount": 94.22,
            "federal_net_due": 29166.51,
            "state_net_due": 2840.62,
            "federal_required_remaining": 24249.86,
            "state_required_remaining": 188.44,
        },
    ),
    "mfj_se_only": (
        dict(
            se_income_ytd=120_000, w2_income=0, w2_federal_withholding=0,
            w2_state_withholding=0, federal_estimated_paid=0,
            state_estimated_paid=0, filing_status="mfj",
            current_quarter=1, income_months=3,
        ),
        {
            "se_income_annualized": 480000.0,
            "w2_income_annualized": 0,
            "se_tax": 35733.12,
            "half_se_deduction": 17866.56,
            "additional_medicare_tax": 1739.52,
            "federal_agi": 462133.44,
            "qbi_deduction": 76138.99,
            "federal_taxable_income": 353794.45,
            "federal_tax": 70106.67,
            "federal_total_liability": 107579.31,
            "state_agi": 0.0,
            "state_tax": 0.0,
            "federal_withholding": 0,
            "state_withholding": 0,
            "federal_quarterly_amount": 24205.34,
            "state_quarterly_amount": 0,
            "federal_net_due": 107579.31,
            "state_net_due": 0,
            "federal_required_remaining": 96821.38,
            "state_required_remaining": 0,
        },
    ),
}


class TestParityWithTheOneW2Estimate:
    """The same households give the same estimate."""

    @pytest.mark.parametrize("name", sorted(_PARITY))
    def test_the_figures_are_unchanged(self, name):
        inputs, expected = _PARITY[name]
        inputs = dict(inputs)
        w2 = _earner(
            wages=inputs.pop("w2_income"),
            fed_wh=inputs.pop("w2_federal_withholding"),
            state_wh=inputs.pop("w2_state_withholding"),
            months=inputs.pop("w2_months", 12),
        )
        se = inputs.pop("se_income_ytd")
        # The one W-2 was the spouse's on a joint return and yours otherwise.
        if inputs["filing_status"] == "mfj":
            you, spouse = _earner(se=se), w2
        else:
            you, spouse = EarnerInputs(**{**w2.__dict__, "se_income_ytd": se}), None
        r = estimate_quarterly_tax(you=you, spouse=spouse, **_PARITY_COMMON, **inputs)
        got = {field: getattr(r, field) for field in expected}
        assert got == pytest.approx(expected, abs=0.005)


def _joint(you, spouse, *, status="mfj", **kw):
    args = dict(
        you=you, spouse=spouse, federal_estimated_paid=0, state_estimated_paid=0,
        filing_status=status, tax_year=2026, current_quarter=4, income_months=12,
    )
    args.update(kw)
    return estimate_quarterly_tax(**args)


class TestEachSpouseHasTheirOwnScheduleSe:
    """Schedule SE is per person; AGI, QBI and Additional Medicare are joint.

    2026: wage base 184,500, net earnings 92.35% of profit, 15.3% under the
    base. 100,000 of profit is 14,129.55 of SE tax, 60,000 is 8,477.73.
    """

    def test_two_schedule_se_figures_are_summed(self):
        r = _joint(_earner(se=100_000), _earner(se=60_000))
        assert round(r.earners["you"]["se_tax"], 2) == 14129.55
        assert round(r.earners["spouse"]["se_tax"], 2) == 8477.73
        assert round(r.se_tax, 2) == 22607.28
        assert r.half_se_deduction == pytest.approx(r.se_tax / 2)
        assert r.se_income_annualized == 160_000
        assert r.se_income_ytd == 160_000

    def test_one_base_each(self):
        # 200,000 each: one person's 184,700 of earnings would pass the base
        # once; two people's pass it once each, so each pays the cap.
        r = _joint(_earner(se=200_000), _earner(se=200_000))
        one = compute_se_tax(200_000, year=2026)[0]
        assert r.se_tax == pytest.approx(2 * one)

    def test_a_spouse_under_the_floor_owes_none_and_you_are_unaffected(self):
        r = _joint(_earner(se=100_000), _earner(se=433))
        assert r.earners["spouse"]["se_tax"] == 0
        assert r.earners["spouse"]["se_net_earnings"] == 0
        assert round(r.se_tax, 2) == 14129.55

    def test_a_spouses_loss_leaves_your_se_tax_and_reduces_agi_and_qbi(self):
        # The spouse's W-2 keeps taxable income high enough that the 20%
        # cap does not bind, so QBI moves by 20% of the loss.
        profit = _joint(
            _earner(se=200_000), _earner(wages=100_000), enable_qbi=True,
        )
        loss = _joint(
            _earner(se=200_000), _earner(se=-20_000, wages=100_000), enable_qbi=True,
        )
        assert loss.earners["spouse"]["se_tax"] == 0
        assert loss.earners["spouse"]["se_income_annualized"] == -20_000
        assert loss.se_tax == profit.se_tax
        assert loss.federal_agi == pytest.approx(profit.federal_agi - 20_000)
        assert loss.qbi_deduction == pytest.approx(profit.qbi_deduction - 4_000)

    def test_a_spouse_is_ignored_off_a_joint_return(self):
        alone = _joint(_earner(se=100_000), None, status="single")
        with_spouse = _joint(
            _earner(se=100_000), _earner(se=60_000, wages=90_000), status="single",
        )
        assert with_spouse.earners["spouse"] is None
        assert with_spouse.federal_total_liability == alone.federal_total_liability
        assert with_spouse.federal_agi == alone.federal_agi
        assert with_spouse.se_income_ytd == 100_000

    def test_no_spouse_on_a_joint_return_is_you_alone(self):
        r = _joint(_earner(se=100_000), None)
        assert r.earners["spouse"] is None
        same = _joint(_earner(se=100_000), _earner())
        assert same.federal_total_liability == r.federal_total_liability

    def test_additional_medicare_uses_the_larger_of_box_1_and_box_3(self):
        # Your box 1 is 120,000 after 30,000 of deferrals; box 3 is 150,000.
        # The spouse's 200,000 of profit is 184,700 of earnings.
        # (150,000 + 184,700 - 250,000) × 0.9% = 762.30. Box 1 would give 492.30.
        r = _joint(_earner(wages=120_000, ss=150_000), _earner(se=200_000))
        assert r.earners["you"]["medicare_wages"] == 150_000
        assert round(r.additional_medicare_tax, 2) == 762.30
        # AGI still counts box 1.
        assert r.w2_income_annualized == 120_000

    def test_additional_medicare_has_one_joint_threshold(self):
        # 150,000 of wages each: under 250,000 alone, 50,000 over together.
        r = _joint(_earner(wages=150_000), _earner(wages=150_000))
        assert round(r.additional_medicare_tax, 2) == 450.00

    def test_each_w2_projects_to_its_own_months(self):
        # Five months in: 50,000 each, a 10-month job and a full-year one.
        r = _joint(
            _earner(wages=50_000, fed_wh=5_000, months=10),
            _earner(wages=50_000, fed_wh=5_000, months=12),
            current_quarter=2, income_months=5,
        )
        assert r.earners["you"]["wages_annualized"] == 100_000
        assert r.earners["spouse"]["wages_annualized"] == 120_000
        assert r.w2_income_annualized == 220_000
        assert r.w2_income == 100_000
        assert r.federal_withholding == 10_000 + 12_000
        assert r.w2_months == 10

    def test_the_earner_block(self):
        r = _joint(
            _earner(se=30_000, wages=60_000, ss=70_000, fed_wh=6_000, state_wh=2_000),
            None, current_quarter=2, income_months=6,
        )
        assert r.earners["you"] == pytest.approx({
            "se_income_ytd": 30_000,
            "se_income_annualized": 60_000,
            "se_net_earnings": 55_410,
            # 44,500 of base left: 44,500 × 12.4% + 55,410 × 2.9%.
            "se_tax": 7_124.89,
            "half_se_deduction": 3_562.445,
            "wages_annualized": 120_000,
            "ss_wages_annualized": 140_000,
            "ss_wage_base_left": 44_500,
            "medicare_wages": 140_000,
            "federal_withholding": 12_000,
            "state_withholding": 4_000,
            "w2_months": 12,
        })
        assert r.earners["spouse"] is None


class TestALossIsAnnualizedLikeAProfit:
    """ISSUE-1258: Form 2210 Schedule AI annualizes all income, losses included.

    Before, ``max(ytd, ytd * 12 / months)`` kept a loss at its YTD figure.
    """

    def test_your_loss_after_three_months_counts_four_times(self):
        # The issue's case: a 6,000 loss in Q1 beside 90,000 of spouse wages.
        flat = _joint(_earner(), _earner(wages=90_000), current_quarter=1, income_months=3)
        loss = _joint(
            _earner(se=-6_000), _earner(wages=90_000), current_quarter=1, income_months=3,
        )
        assert loss.earners["you"]["se_income_ytd"] == -6_000
        assert loss.earners["you"]["se_income_annualized"] == pytest.approx(-24_000)
        assert loss.earners["you"]["se_tax"] == 0
        assert loss.se_income_annualized == pytest.approx(-24_000)
        assert loss.federal_agi == pytest.approx(flat.federal_agi - 24_000)

    def test_a_spouses_loss_is_annualized_the_same(self):
        r = _joint(
            _earner(se=50_000), _earner(se=-10_000), current_quarter=2, income_months=5,
        )
        assert r.earners["spouse"]["se_income_annualized"] == pytest.approx(-24_000)
        assert r.earners["you"]["se_income_annualized"] == pytest.approx(120_000)
        assert r.se_income_annualized == pytest.approx(96_000)

    def test_a_loss_and_a_profit_of_the_same_size_move_agi_equally(self):
        flat = _joint(_earner(), None, status="single", current_quarter=3, income_months=8)
        profit = _joint(_earner(se=8_000), None, status="single", current_quarter=3, income_months=8)
        loss = _joint(_earner(se=-8_000), None, status="single", current_quarter=3, income_months=8)
        assert profit.se_income_annualized == pytest.approx(12_000)
        assert loss.se_income_annualized == pytest.approx(-12_000)
        assert loss.federal_agi == pytest.approx(flat.federal_agi - 12_000)

    def test_a_full_year_loss_is_its_ytd_figure(self):
        r = _joint(_earner(se=-20_000), _earner(wages=100_000))
        assert r.earners["you"]["se_income_annualized"] == -20_000


class TestApplyBrackets:
    def test_zero_income(self):
        brackets = [(0, 0.10), (10000, 0.20)]
        assert apply_brackets(0, brackets) == 0

    def test_negative_income(self):
        brackets = [(0, 0.10), (10000, 0.20)]
        assert apply_brackets(-5000, brackets) == 0

    def test_single_bracket(self):
        brackets = [(0, 0.10), (10000, 0.20)]
        # $5,000 income: 5000 * 0.10 = 500
        assert apply_brackets(5000, brackets) == 500

    def test_spans_two_brackets(self):
        brackets = [(0, 0.10), (10000, 0.20)]
        # $15,000: 10000 * 0.10 + 5000 * 0.20 = 1000 + 1000 = 2000
        assert apply_brackets(15000, brackets) == 2000

    def test_federal_mfj_2025_known_scenario(self):
        # Verify against known 2025 MFJ brackets
        # Taxable income = $200,000
        # 0-23,850 @ 10% = 2,385
        # 23,850-96,950 @ 12% = 8,772
        # 96,950-200,000 = 103,050 @ 22% = 22,671
        # Total = 33,828
        from istota.money.core.tax import federal_rates
        brackets = federal_rates(2025).brackets("mfj")
        assert round(apply_brackets(200_000, brackets), 2) == 33828.00


class TestComputeFederalTax:
    def test_mfj_w2_only(self):
        # AGI = $150,000 (all W-2)
        # 2025 MFJ standard deduction = 31,500 (OBBBA; 2025 Form 1040 instructions)
        # Taxable = 118,500
        # 0-23,850 @ 10% = 2,385
        # 23,850-96,950 @ 12% = 8,772
        # 96,950-118,500 = 21,550 @ 22% = 4,741
        # Total = 15,898
        taxable, std_ded, tax = compute_federal_tax(150_000, "mfj", 2025)
        assert std_ded == 31_500
        assert taxable == 118_500
        assert round(tax, 2) == 15898.00

    def test_mfj_with_se_deduction_in_agi(self):
        # AGI = $193,000 (already reduced by $7,000 half-SE above the line)
        # Taxable = 193000 - 31500 = 161,500
        # 0-23,850 @ 10% = 2,385
        # 23,850-96,950 @ 12% = 8,772
        # 96,950-161,500 = 64,550 @ 22% = 14,201
        # Total = 25,358
        taxable, std_ded, tax = compute_federal_tax(193_000, "mfj", 2025)
        assert taxable == 161_500
        assert round(tax, 2) == 25358.00

    def test_with_qbi_deduction(self):
        # AGI = $150,000, QBI deduction = $10,000
        # Taxable = 150000 - 31500 - 10000 = 108,500
        # 0-23,850 @ 10% = 2,385
        # 23,850-96,950 @ 12% = 8,772
        # 96,950-108,500 = 11,550 @ 22% = 2,541
        # Total = 13,698
        taxable, std_ded, tax = compute_federal_tax(
            150_000, "mfj", 2025, qbi_deduction=10_000,
        )
        assert taxable == 108_500
        assert round(tax, 2) == 13698.00

    def test_income_below_standard_deduction(self):
        taxable, std_ded, tax = compute_federal_tax(20_000, "mfj", 2025)
        assert taxable == 0
        assert tax == 0

    def test_single_filer(self):
        # AGI = $80,000, single
        # 2025 single standard deduction = 15,750 (OBBBA)
        # Taxable = 64,250
        # 0-11,925 @ 10% = 1,192.50
        # 11,925-48,475 @ 12% = 4,386
        # 48,475-64,250 = 15,775 @ 22% = 3,470.50
        # Total = 9,049
        taxable, std_ded, tax = compute_federal_tax(80_000, "single", 2025)
        assert std_ded == 15_750
        assert taxable == 64_250
        assert round(tax, 2) == 9049.00


class TestYearSpecificFederalRates:
    """The live defect: 2026 estimates were computed from 2025 law.

    The 2026 rate rows were byte-for-byte copies of the 2025 rows, so every
    figure below was silently the previous year's. These pin the years apart at
    the level a user actually reaches — the computation, not the data file.
    """

    def test_2026_uses_its_own_standard_deduction(self):
        _, std_2025, _ = compute_federal_tax(300_000, "mfj", 2025)
        _, std_2026, _ = compute_federal_tax(300_000, "mfj", 2026)
        assert std_2025 == 31_500
        assert std_2026 == 32_200

    def test_2026_uses_its_own_brackets(self):
        # Same AGI, different years: the 2026 bands are wider, so the tax is
        # lower. Equal figures would mean the copy is back.
        _, _, tax_2025 = compute_federal_tax(300_000, "mfj", 2025)
        _, _, tax_2026 = compute_federal_tax(300_000, "mfj", 2026)
        assert tax_2026 < tax_2025

    def test_2026_uses_its_own_social_security_wage_base(self):
        # Above the wage base in both years, so the SS portion is capped at it
        # and the difference is exactly the extra 8,400 of base at 12.4%.
        se_2025, _ = compute_se_tax(400_000, year=2025)
        se_2026, _ = compute_se_tax(400_000, year=2026)
        assert round(se_2026 - se_2025, 2) == round((184_500 - 176_100) * 0.124, 2)

    def test_qbi_phaseout_range_widened_for_2026(self):
        # OBBBA widened the MFJ phase-in range to 150k. An AGI 120k above the
        # threshold is fully phased out under the old 100k range and only
        # partly phased out under the new one.
        agi = 403_500 + 120_000
        common = dict(
            you=_earner(se=agi), spouse=None, federal_estimated_paid=0,
            state_estimated_paid=0, filing_status="mfj", enable_qbi=True,
            current_quarter=4, income_months=12,
        )
        r2026 = estimate_quarterly_tax(tax_year=2026, **common)
        assert r2026.qbi_deduction > 0

    def test_unknown_future_year_falls_back_rather_than_zeroing(self):
        # Nothing is bundled for 2031, so it resolves to the newest year. The
        # figures are wrong, but the estimate is computable and the resolver
        # reports the substitution rather than staying silent about it.
        _, std, tax = compute_federal_tax(300_000, "mfj", 2031)
        assert std == 32_200
        assert tax > 0
        assert federal_rates(2031).is_fallback is True
        assert federal_rates(2031).year == 2026


class TestComputeStateTax:
    """California, the one graduated state we bundle."""

    def _ca(self, income, status="mfj", year=2025):
        return compute_state_tax(income, "CA", status, year)

    def test_mfj_basic(self):
        # AGI = $150,000, MFJ
        # CA 2025 MFJ standard deduction = 11,412
        # Taxable = 138,588
        # CA MFJ brackets 2025 (FTB Schedule Y):
        # 0-22,158 @ 1% = 221.58
        # 22,158-52,528 @ 2% = 607.40
        # 52,528-82,904 @ 4% = 1,215.04
        # 82,904-115,084 @ 6% = 1,930.80
        # 115,084-138,588 @ 8% = 1,880.32
        # Total = 5,855.14
        r = self._ca(150_000)
        assert r.available is True
        assert r.standard_deduction == 11_412
        assert r.taxable_income == 138_588
        assert round(r.tax, 2) == 5855.14

    def test_single_basic(self):
        # AGI = $80,000, single
        # CA 2025 single standard deduction = 5,706
        # Taxable = 74,294
        # 0-11,079 @ 1% = 110.79
        # 11,079-26,264 @ 2% = 303.70
        # 26,264-41,452 @ 4% = 607.52
        # 41,452-57,542 @ 6% = 965.40
        # 57,542-72,724 @ 8% = 1,214.56
        # 72,724-74,294 @ 9.3% = 146.01
        # Total = 3,347.98
        r = self._ca(80_000, "single")
        assert r.standard_deduction == 5_706
        assert r.taxable_income == 74_294
        assert round(r.tax, 2) == 3347.98

    def test_income_below_standard_deduction(self):
        r = self._ca(5_000)
        assert r.taxable_income == 0
        assert r.tax == 0

    def test_single_high_income_12_3_bracket(self):
        # The 12.3% band starts at $742,953 of taxable income for single, well
        # below the $1M surcharge threshold — the two are unrelated.
        marginal = (self._ca(850_000, "single").tax - self._ca(800_000, "single").tax) / 50_000
        assert abs(marginal - 0.123) < 0.001

    def test_mfj_above_1m_behavioral_health_surcharge(self):
        # The 1% Behavioral Health Services surcharge applies above $1M of
        # taxable income, so the 11.3% band reads 12.3% there.
        marginal = (self._ca(1_060_000).tax - self._ca(1_020_000).tax) / 40_000
        assert abs(marginal - 0.123) < 0.001

    def test_mfj_top_band_carries_the_surcharge_too(self):
        # Above $1,485,906 it is 12.3% + 1% = 13.3%.
        marginal = (self._ca(1_550_000).tax - self._ca(1_500_000).tax) / 50_000
        assert abs(marginal - 0.133) < 0.001


class TestAdditionalMedicareTax:
    def test_below_threshold_mfj(self):
        # Combined income below $250K MFJ threshold: no additional Medicare
        result = estimate_quarterly_tax(
            you=_earner(se=50_000),
            spouse=None,
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            current_quarter=1,
        )
        # Annualized SE = 200K, SE taxable = 200K * 0.9235 = 184,700 < $250K
        assert result.additional_medicare_tax == 0

    def test_above_threshold_mfj(self):
        # SE income high enough that combined > $250K
        result = estimate_quarterly_tax(
            you=_earner(se=100_000),  # annualized to $400K
            spouse=None,
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            current_quarter=1,
        )
        # Annualized SE = $400K, SE taxable = $400K * 0.9235 = $369,400
        # Additional Medicare = ($369,400 - $250,000) * 0.009 = $1,074.60
        assert round(result.additional_medicare_tax, 2) == 1074.60
        # Should be included in federal total liability
        assert result.federal_total_liability == result.federal_tax + result.se_tax + result.additional_medicare_tax

    def test_combined_w2_and_se(self):
        # W-2 + SE combined exceeds threshold
        result = estimate_quarterly_tax(
            you=_earner(se=25_000),  # annualized to $100K
            spouse=_earner(wages=50_000, fed_wh=7_500, state_wh=3_000),  # annualized to $200K
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            current_quarter=1,
        )
        # SE taxable = $100K * 0.9235 = $92,350
        # Combined = $200K + $92,350 = $292,350
        # Additional Medicare = ($292,350 - $250,000) * 0.009 = $381.15
        assert round(result.additional_medicare_tax, 2) == 381.15

    def test_single_lower_threshold(self):
        # Single threshold is $200K, lower than MFJ $250K
        result = estimate_quarterly_tax(
            you=_earner(se=75_000),  # annualized to $300K
            spouse=None,
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="single",
            tax_year=2025,
            current_quarter=1,
        )
        # SE taxable = $300K * 0.9235 = $277,050
        # Additional Medicare = ($277,050 - $200,000) * 0.009 = $693.45
        assert round(result.additional_medicare_tax, 2) == 693.45


class TestEstimateQuarterlyTax:
    def test_annualized_q1(self):
        result = estimate_quarterly_tax(
            you=_earner(se=25_000),
            spouse=_earner(wages=30_000, fed_wh=4_500, state_wh=1_800),  # YTD Q1
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            current_quarter=1,
            state="CA",
        )
        assert result.tax_year == 2025
        assert result.quarter == 1
        # SE annualized: 25000 * 4 = 100,000
        assert result.se_income_annualized == 100_000
        # W-2 annualized: 30000 * 4 = 120,000
        assert result.w2_income_annualized == 120_000
        # SE tax on 100k annualized (W-2 is spouse's, doesn't affect SE person's SS cap)
        # SE taxable = 92350, full 15.3%: SS = 92350 * 0.124 = 11451.40, Medicare = 92350 * 0.029 = 2678.15
        assert round(result.se_tax, 2) == 14129.55
        # AGI = SE + W-2 - half SE deduction
        half_se = result.half_se_deduction
        assert result.federal_agi == 100_000 + 120_000 - half_se
        # Total liability includes income tax + SE tax + additional Medicare
        assert result.federal_total_liability == result.federal_tax + result.se_tax + result.additional_medicare_tax
        assert result.federal_total_liability > 0
        assert result.state_tax > 0
        # Withholding is annualized too: 4500 * 4 = 18000
        assert result.federal_withholding == 18_000
        assert result.state_withholding == 7_200
        # Quarters remaining from Q1 = 4
        assert result.quarters_remaining == 4
        # Federal Q1: 22.5% of the annualized tax (Schedule AI line 20), less a
        # quarter of the year's withholding (§ 6654(g)).
        assert result.federal_quarterly_amount == round(
            result.federal_total_liability * 0.225 - result.federal_withholding * 0.25, 2
        )

    def test_annualized_q3_with_prior_payments(self):
        result = estimate_quarterly_tax(
            you=_earner(se=75_000),
            spouse=_earner(wages=90_000, fed_wh=13_500, state_wh=5_400),
            federal_estimated_paid=10_000,
            state_estimated_paid=3_000,
            filing_status="mfj",
            tax_year=2025,
            current_quarter=3,
        )
        assert result.quarter == 3
        # SE annualized: 75000 * (12/8) = 112,500 (IRS Q3 period = 8 months, x1.5)
        assert result.se_income_annualized == 112_500
        # W-2 annualized: 90000 projected from 8 months to a full year = 135,000
        assert result.w2_income_annualized == 135_000
        # Federal estimated paid reduces net due
        assert result.federal_estimated_paid == 10_000
        assert result.state_estimated_paid == 3_000
        # Quarters remaining from Q3 = 2
        assert result.quarters_remaining == 2
        # Federal Q3: 67.5% of the annualized tax, less three quarters of the
        # withholding and the $10K already paid.
        assert result.federal_quarterly_amount == round(
            max(0, result.federal_total_liability * 0.675
                - result.federal_withholding * 0.75 - 10_000), 2
        )

    def test_safe_harbor_high_income_uses_110_pct(self):
        # Prior-year AGI > $150K: safe harbor uses 110% of prior year tax
        result = estimate_quarterly_tax(
            you=_earner(se=25_000),
            spouse=_earner(wages=30_000, fed_wh=4_500, state_wh=1_800),
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            prior_year_federal_tax=40_000,
            prior_year_state_tax=12_000,
            prior_year_agi=200_000,
            current_quarter=1,
            state="CA",
        )
        # Prior-year AGI is above $150K, so line 12b is 110% of 40,000. The
        # payment is the smaller of that and 90% of this year's tax, less the
        # annualized withholding of 18,000, a quarter of it in Q1.
        fed = result.federal_required_annual_payment
        assert fed["prior_year"] == pytest.approx(44_000)
        assert fed["amount"] == pytest.approx(
            min(44_000, 0.90 * result.federal_total_liability)
        )
        assert result.federal_quarterly_amount == round(
            max(0, (fed["amount"] - 18_000) * 0.25), 2
        )
        # State: 110% of 12,000 against 90% of the state tax, less 7,200
        # withheld; California's Q1 is 30%.
        state = result.state_required_annual_payment
        assert state["prior_year"] == pytest.approx(13_200)
        assert result.state_quarterly_amount == round(
            max(0, (state["amount"] - 7_200) * 0.30), 2
        )

    def test_safe_harbor_low_income_uses_100_pct(self):
        # Prior-year AGI <= $150K: safe harbor uses 100% of prior year tax
        result = estimate_quarterly_tax(
            you=_earner(se=5_000),  # annualized to $20K
            spouse=_earner(wages=30_000, fed_wh=4_500, state_wh=1_800),  # annualized to $120K
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            prior_year_federal_tax=20_000,
            prior_year_state_tax=6_000,
            prior_year_agi=140_000,
            current_quarter=1,
        )
        # Prior-year AGI $140K < $150K, so line 12b is 100% of 20,000. The
        # payment is the smaller of that and 90% of this year's tax, less the
        # annualized withholding of 18,000, a quarter of it in Q1.
        fed = result.federal_required_annual_payment
        assert result.safe_harbor_multiplier == 1.00
        assert fed["prior_year"] == pytest.approx(20_000)
        assert result.federal_quarterly_amount == round(
            max(0, (fed["amount"] - 18_000) / 4), 2
        )

    def test_withholding_exceeds_liability(self):
        # High withholding, low SE income -- nothing due
        result = estimate_quarterly_tax(
            you=_earner(se=5_000),
            spouse=_earner(wages=40_000, fed_wh=15_000, state_wh=8_000),
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            current_quarter=1,
        )
        # With low income and high withholding, net due should be <= 0
        assert result.federal_quarterly_amount == 0
        assert result.state_quarterly_amount == 0

    def test_qbi_deduction_reduces_tax(self):
        without_qbi = estimate_quarterly_tax(
            you=_earner(se=50_000),
            spouse=None,
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            enable_qbi=False,
            current_quarter=1,
        )
        with_qbi = estimate_quarterly_tax(
            you=_earner(se=50_000),
            spouse=None,
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            enable_qbi=True,
            current_quarter=1,
        )
        assert with_qbi.qbi_deduction > 0
        assert with_qbi.federal_tax < without_qbi.federal_tax

    def test_qbi_capped_at_taxable_income(self):
        # Low income scenario: QBI should not exceed 20% of taxable income
        result = estimate_quarterly_tax(
            you=_earner(se=10_000),  # annualized to $40K
            spouse=None,
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            enable_qbi=True,
            current_quarter=1,
        )
        # SE annualized = $40K, AGI = $40K - half_se
        # Taxable before QBI = AGI - $31.5K std ded = ~$5.7K
        # 20% of SE income = $8K, but 20% of taxable = ~$1.1K
        # QBI should be capped at the lower amount
        taxable_before_qbi = max(0, result.federal_agi - result.federal_standard_deduction)
        assert result.qbi_deduction <= taxable_before_qbi * 0.20 + 0.01  # floating point

    def test_qbi_phaseout_high_income(self):
        # Very high income: QBI should be zero (sole prop, no W-2 employees)
        result = estimate_quarterly_tax(
            you=_earner(se=200_000),  # annualized to $800K
            spouse=None,
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            enable_qbi=True,
            current_quarter=1,
        )
        # AGI ~ $800K - half_se >> $394,600 + $100K phase-out range
        assert result.qbi_deduction == 0


    def test_ca_installment_schedule(self):
        """CA uses 30/40/0/30 quarterly split, not equal 25% like federal."""
        base_kwargs = dict(
            you=_earner(se=50_000),
            spouse=None,
            federal_estimated_paid=0,
            state_estimated_paid=0,
            filing_status="mfj",
            tax_year=2025,
            current_quarter=1,
            state="CA",
        )
        q1 = estimate_quarterly_tax(**base_kwargs)
        # State total required = state tax - state_withholding (both 0 withholding here)
        state_total = q1.state_total_liability
        assert state_total > 0
        # Q1 = 90% of the 30% share: the applicable percentage on CA's schedule
        assert q1.state_quarterly_amount == round(state_total * 0.90 * 0.30, 2)

        # Q2 = cumulative 90% of 70%, minus what Q1 paid
        q2 = estimate_quarterly_tax(
            **{**base_kwargs, "current_quarter": 2, "you": _earner(se=100_000),
               "state_estimated_paid": q1.state_quarterly_amount}
        )
        state_total_q2 = q2.state_total_liability
        expected_q2 = round(
            max(0, state_total_q2 * 0.90 * 0.70 - q1.state_quarterly_amount), 2
        )
        assert q2.state_quarterly_amount == expected_q2

        # Q3 = 0% (cumulative stays at 70%)
        q3 = estimate_quarterly_tax(
            **{**base_kwargs, "current_quarter": 3, "you": _earner(se=150_000),
               "state_estimated_paid": 5000}
        )
        state_total_q3 = q3.state_total_liability
        cumulative_q3 = state_total_q3 * 0.90 * 0.70
        expected_q3 = round(max(0, cumulative_q3 - 5000), 2)
        assert q3.state_quarterly_amount == expected_q3

        # Q4 = the rest (cumulative 90% of 100%)
        q4 = estimate_quarterly_tax(
            **{**base_kwargs, "current_quarter": 4, "you": _earner(se=200_000),
               "state_estimated_paid": 8000}
        )
        state_total_q4 = q4.state_total_liability
        expected_q4 = round(max(0, state_total_q4 * 0.90 - 8000), 2)
        assert q4.state_quarterly_amount == expected_q4


class TestPaymentQuarterFromDate:
    """The payment quarter for a date. June 15 is the Q2 due date, not Q3 —
    the boundary that produced wrong numbers when resolved in server time."""

    @pytest.mark.parametrize("d,expected", [
        (date(2026, 1, 1), 1),
        (date(2026, 3, 31), 1),
        (date(2026, 4, 15), 1),    # Q1 due date
        (date(2026, 4, 16), 2),
        (date(2026, 6, 15), 2),    # Q2 due date
        (date(2026, 6, 16), 3),
        (date(2026, 9, 15), 3),    # Q3 due date
        (date(2026, 9, 16), 4),
        (date(2026, 12, 31), 4),
    ])
    def test_boundaries(self, d, expected):
        assert payment_quarter_from_date(d) == expected

    def test_next_year_without_tax_year_is_legacy_q1(self):
        # Backward compatible: with no tax_year, a January date reads as Q1.
        assert payment_quarter_from_date(date(2027, 1, 15)) == 1


class TestPaymentQuarterCrossYear:
    """The Q4 payment for tax year Y is due Jan 15 of Y+1. A bare date in
    January would read as Q1; passing the tax year resolves it to Q4."""

    @pytest.mark.parametrize("d,expected", [
        (date(2027, 1, 1), 4),     # Q4 window opens in the new year
        (date(2027, 1, 15), 4),    # Q4 due date
        (date(2027, 2, 1), 4),     # filed late — still the Q4 payment
        (date(2027, 6, 30), 4),    # very late
    ])
    def test_year_after_tax_year_is_q4(self, d, expected):
        assert payment_quarter_from_date(d, tax_year=2026) == expected

    @pytest.mark.parametrize("d,expected", [
        (date(2026, 4, 15), 1),
        (date(2026, 6, 15), 2),
        (date(2026, 9, 15), 3),
        (date(2026, 11, 1), 4),    # within the tax year, post-Sep -> Q4
    ])
    def test_same_year_unchanged(self, d, expected):
        assert payment_quarter_from_date(d, tax_year=2026) == expected

    def test_before_tax_year_is_q1(self):
        # Pre-paying before the tax year even starts: floor at Q1.
        assert payment_quarter_from_date(date(2025, 12, 1), tax_year=2026) == 1


class TestAnnualizationMonths:
    """IRS annualized-income installment periods: Q1=3, Q2=5, Q3=8, Q4=12 months."""

    def test_irs_periods_match_form_2210(self):
        assert ANNUALIZATION_PERIOD_END_MONTH == {1: 3, 2: 5, 3: 8, 4: 12}

    @pytest.mark.parametrize("quarter,expected", [(1, 3), (2, 5), (3, 8), (4, 12)])
    def test_full_period_without_today(self, quarter, expected):
        assert annualization_months(quarter, 2026) == expected

    @pytest.mark.parametrize("quarter,today,expected", [
        (1, date(2026, 4, 15), 3),    # on each due date the period is complete
        (2, date(2026, 6, 15), 5),
        (3, date(2026, 9, 15), 8),
        (4, date(2027, 1, 15), 12),   # Q4 settles in the next calendar year
    ])
    def test_on_time_periods_complete(self, quarter, today, expected):
        assert annualization_months(quarter, 2026, today) == expected

    @pytest.mark.parametrize("quarter,today,expected", [
        (3, date(2026, 6, 16), 5),    # Q3 mis-selected mid-June: only 5 months real
        (2, date(2026, 5, 20), 4),    # Q2 computed early in May: 4 complete months
        (4, date(2026, 6, 15), 5),    # Q4 mid-June: capped hard
        (1, date(2026, 2, 10), 1),    # Q1 in February: 1 complete month
    ])
    def test_caps_to_elapsed_when_period_incomplete(self, quarter, today, expected):
        assert annualization_months(quarter, 2026, today) == expected

    def test_before_tax_year_floors_at_one(self):
        assert annualization_months(1, 2026, date(2025, 12, 1)) == 1


class TestIrsAnnualizationFactors:
    """SE income annualizes by 12/period: Q1 x4, Q2 x2.4, Q3 x1.5, Q4 x1."""

    @pytest.mark.parametrize("quarter,factor", [(1, 4.0), (2, 2.4), (3, 1.5), (4, 1.0)])
    def test_se_factor_per_quarter(self, quarter, factor):
        result = estimate_quarterly_tax(
            you=_earner(se=10_000), spouse=None,
            federal_estimated_paid=0, state_estimated_paid=0,
            filing_status="mfj", tax_year=2026, current_quarter=quarter,
        )
        assert result.annualization_months == ANNUALIZATION_PERIOD_END_MONTH[quarter]
        assert round(result.se_income_annualized, 2) == round(10_000 * factor, 2)


class TestW2ProjectionNeverBelowYtd:
    """An annualized figure can never be below year-to-date while employed."""

    def test_reported_bug_scenario(self):
        # w2 YTD 80,000 with an 8-month job, computed at Q3. The old code scaled
        # by 8/9 -> 71,111 (below YTD). It must be >= YTD.
        result = estimate_quarterly_tax(
            you=_earner(wages=80_000, fed_wh=10_000, state_wh=6_000, months=8),
            spouse=None, federal_estimated_paid=0, state_estimated_paid=0,
            filing_status="mfj", tax_year=2026, current_quarter=3,
        )
        # Q3 full period = 8 months; project 8 -> 8 months = YTD exactly.
        assert result.w2_income_annualized == 80_000
        assert result.w2_income_annualized >= 80_000

    def test_contradictory_employment_months_clamps_to_ytd(self):
        # 8 months of data but a claimed 6-month job: raw projection dips below
        # YTD; the clamp holds it at YTD.
        result = estimate_quarterly_tax(
            you=_earner(wages=80_000, months=6), spouse=None,
            federal_estimated_paid=0, state_estimated_paid=0,
            filing_status="mfj", tax_year=2026, current_quarter=3,
            income_months=8,
        )
        assert result.w2_income_annualized == 80_000

    def test_partial_year_projection_and_withholding(self):
        # 50,000 over 5 months, a 10-month job -> 50000/5*10 = 100,000.
        result = estimate_quarterly_tax(
            you=_earner(wages=50_000, fed_wh=5_000, months=10), spouse=None,
            federal_estimated_paid=0, state_estimated_paid=0,
            filing_status="mfj", tax_year=2026, current_quarter=2,
            income_months=5,
        )
        assert result.w2_income_annualized == 100_000
        # Withholding scales by the same ratio: 5000/5*10 = 10,000.
        assert result.federal_withholding == 10_000


class TestIncomeMonthsOverride:
    def test_income_months_overrides_quarter_period(self):
        # Q3 normally annualizes from 8 months (x1.5). With only 5 months of
        # real data, income_months=5 annualizes x2.4 instead.
        result = estimate_quarterly_tax(
            you=_earner(se=10_000), spouse=None,
            federal_estimated_paid=0, state_estimated_paid=0,
            filing_status="mfj", tax_year=2026, current_quarter=3, income_months=5,
        )
        assert result.annualization_months == 5
        assert round(result.se_income_annualized, 2) == 24_000.00

    def test_q3_selected_midyear_does_not_underproject(self):
        # The exact reported bug: Q3 on June 16 with ~5 months of data. The cap
        # annualizes x2.4 (5 mo), not the buggy x1.333 (treating it as 9 mo).
        today = date(2026, 6, 16)
        months = annualization_months(3, 2026, today)
        assert months == 5
        result = estimate_quarterly_tax(
            you=_earner(se=33_391.01), spouse=_earner(wages=80_000, months=8),
            federal_estimated_paid=0, state_estimated_paid=0,
            filing_status="mfj", tax_year=2026,
            current_quarter=3, income_months=months,
        )
        # 33,391.01 x 12/5 = 80,138.42 (not the buggy 44,521.35).
        assert round(result.se_income_annualized, 2) == 80_138.42
        # 80,000 / 5 * 8 = 128,000, and never below the 80,000 YTD.
        assert result.w2_income_annualized == 128_000
        assert result.w2_income_annualized >= 80_000


class TestYearLongConvergence:
    """A steady income rate must yield the same full-year projection at every
    payment date — Q1 through Q4 converge when each period's data is complete."""

    @pytest.mark.parametrize("quarter", [1, 2, 3, 4])
    def test_se_income_converges(self, quarter):
        monthly = 5_000.0          # true annual SE = 60,000
        months = ANNUALIZATION_PERIOD_END_MONTH[quarter]
        result = estimate_quarterly_tax(
            you=_earner(se=monthly * months), spouse=None,
            federal_estimated_paid=0, state_estimated_paid=0,
            filing_status="mfj", tax_year=2026, current_quarter=quarter,
        )
        assert round(result.se_income_annualized, 2) == 60_000.00

    @pytest.mark.parametrize("quarter", [1, 2, 3, 4])
    def test_w2_full_year_converges(self, quarter):
        monthly = 6_000.0          # true annual W-2 = 72,000
        months = ANNUALIZATION_PERIOD_END_MONTH[quarter]
        result = estimate_quarterly_tax(
            you=_earner(wages=monthly * months, fed_wh=900.0 * months, months=12),
            spouse=None, federal_estimated_paid=0, state_estimated_paid=0,
            filing_status="mfj", tax_year=2026, current_quarter=quarter,
        )
        assert round(result.w2_income_annualized, 2) == 72_000.00
        # Withholding annualizes consistently: 900 * 12 = 10,800.
        assert round(result.federal_withholding, 2) == 10_800.00

    @pytest.mark.parametrize("quarter", [1, 2, 3, 4])
    def test_w2_partial_year_converges(self, quarter):
        # 8-month job at 6,000/mo -> true annual W-2 = 48,000. At Q4 the YTD
        # spans 12 calendar months but income only in 8; the clamp keeps it right.
        monthly, employment_months = 6_000.0, 8
        period = ANNUALIZATION_PERIOD_END_MONTH[quarter]
        ytd = monthly * min(period, employment_months)
        result = estimate_quarterly_tax(
            you=_earner(wages=ytd, months=employment_months), spouse=None,
            federal_estimated_paid=0, state_estimated_paid=0,
            filing_status="mfj", tax_year=2026, current_quarter=quarter,
        )
        assert round(result.w2_income_annualized, 2) == 48_000.00


class TestDateDrivenEndToEnd:
    """Mirror the route flow: today -> payment quarter -> annualization months
    -> estimate, at each due date with a steady income rate. Same annual result."""

    @pytest.mark.parametrize("today", [
        date(2026, 4, 15), date(2026, 6, 15),
        date(2026, 9, 15), date(2027, 1, 15),
    ])
    def test_steady_income_same_annual_on_each_due_date(self, today):
        monthly_se, monthly_w2 = 4_000.0, 7_000.0  # annual SE 48k, W-2 84k
        quarter = payment_quarter_from_date(today, tax_year=2026)
        months = annualization_months(quarter, 2026, today)
        if today == date(2027, 1, 15):
            assert quarter == 4  # cross-year Q4 resolves correctly
        result = estimate_quarterly_tax(
            you=_earner(se=monthly_se * months),
            spouse=_earner(wages=monthly_w2 * months, months=12),
            federal_estimated_paid=0, state_estimated_paid=0,
            filing_status="mfj", tax_year=2026,
            current_quarter=quarter, income_months=months,
        )
        assert round(result.se_income_annualized, 2) == 48_000.00
        assert round(result.w2_income_annualized, 2) == 84_000.00


class TestParseTaxConfig:
    def test_minimal_config(self, tmp_path):
        config_file = tmp_path / "tax.toml"
        config_file.write_text(
            '[tax]\n'
            'filing_status = "mfj"\n'
            'tax_year = 2025\n'
        )
        config = parse_tax_config(config_file)
        assert config.filing_status == "mfj"
        assert config.tax_year == 2025
        assert config.you.wages == 0
        assert config.enable_qbi_deduction is False
        assert config.se_income_accounts == ["Income:ScheduleC"]

    def test_reads_both_earners(self, tmp_path):
        config_file = tmp_path / "tax.toml"
        config_file.write_text(
            '[tax.w2]\nincome = 90000\nss_wages = 85000\nmonths = 6\n'
            '[tax.spouse.w2]\nincome = 60000\nfederal_withholding = 7000\n'
            '[tax.spouse.se]\nincome_ytd = 12000\n'
        )
        config = parse_tax_config(config_file)
        assert config.you == EarnerInputs(wages=90_000, ss_wages=85_000, w2_months=6)
        assert config.spouse == EarnerInputs(
            wages=60_000, federal_withholding=7_000, se_income_ytd=12_000,
        )

    def test_unknown_filing_status_is_refused_by_name(self, tmp_path):
        # The estimate indexes the per-status thresholds strictly, so an
        # unvalidated legacy status would surface as a bare KeyError.
        config_file = tmp_path / "tax.toml"
        config_file.write_text('[tax]\nfiling_status = "married"\n')
        with pytest.raises(ValueError, match="unknown filing status: married"):
            parse_tax_config(config_file)

    def test_full_config(self, tmp_path):
        config_file = tmp_path / "tax.toml"
        config_file.write_text(
            '[tax]\n'
            'filing_status = "single"\n'
            'tax_year = 2026\n\n'
            '[tax.w2]\n'
            'income = 120000\n'
            'federal_withholding = 18000\n'
            'state_withholding = 6000\n\n'
            '[tax.estimated_payments]\n'
            'federal = 8000\n'
            'state = 2000\n\n'
            '[tax.options]\n'
            'enable_qbi_deduction = true\n\n'
            '[tax.accounts]\n'
            'se_income = ["Income:Consulting"]\n'
            'se_expenses = ["Expenses:Consulting"]\n\n'
            '[tax.safe_harbor]\n'
            'prior_year_federal_tax = 35000\n'
            'prior_year_state_tax = 12000\n'
            'prior_year_agi = 180000\n'
            'prior_year_state_agi = -4000\n'
        )
        config = parse_tax_config(config_file)
        assert config.filing_status == "single"
        assert config.tax_year == 2026
        assert config.you.wages == 120_000
        assert config.you.federal_withholding == 18_000
        assert config.you.state_withholding == 6_000
        assert config.federal_estimated_paid == 8_000
        assert config.state_estimated_paid == 2_000
        assert config.enable_qbi_deduction is True
        assert config.se_income_accounts == ["Income:Consulting"]
        assert config.se_expense_accounts == ["Expenses:Consulting"]
        assert config.prior_year_federal_tax == 35_000
        assert config.prior_year_state_tax == 12_000
        assert config.prior_year_agi == 180_000
        assert config.prior_year_state_agi == -4_000


class TestQbiPhaseoutBasis:
    """Section 199A phases on taxable income, not AGI.

    § 199A(e)(2) defines the threshold against taxable income computed without
    regard to the QBI deduction — which is AGI less the standard deduction. The
    code tested `federal_agi > threshold`, so the phase-out began a whole
    standard deduction ($32,200 MFJ for 2026) of income too early. The cap two
    lines below already used the right basis, so the two disagreed.
    """

    def _estimate(self, se, w2, year=2026, status="mfj"):
        return estimate_quarterly_tax(
            you=_earner(se=se), spouse=_earner(wages=w2), federal_estimated_paid=0,
            state_estimated_paid=0, filing_status=status, tax_year=year,
            enable_qbi=True, current_quarter=4, income_months=12,
        )

    def test_income_between_the_two_bases_is_not_phased_out(self):
        # AGI above the threshold but taxable income below it: phasing on AGI
        # cuts the deduction here, phasing on taxable income does not.
        r = self._estimate(se=60_000, w2=360_000)
        taxable_before_qbi = r.federal_agi - r.federal_standard_deduction
        assert r.federal_agi > 403_500        # over on the wrong basis
        assert taxable_before_qbi < 403_500   # under on the right one
        # QBI is net profit less the deductible half of SE tax (#1043):
        # half SE = 55,410 × 15.3% / 2 = 4,238.865, and
        # 20% × (60,000 - 4,238.865) = 11,152.227.
        assert round(r.half_se_deduction, 3) == 4238.865
        assert round(r.qbi_deduction, 2) == 11152.23

    def test_the_phase_out_still_reaches_zero_above_the_range(self):
        r = self._estimate(se=60_000, w2=700_000)
        assert r.qbi_deduction == 0

    def test_partial_phase_out_is_measured_from_taxable_income(self):
        r = self._estimate(se=60_000, w2=450_000)
        taxable_before_qbi = r.federal_agi - r.federal_standard_deduction
        assert 403_500 < taxable_before_qbi < 403_500 + 150_000
        expected = (60_000 - r.half_se_deduction) * 0.20 * (
            1 - (taxable_before_qbi - 403_500) / 150_000
        )
        assert round(r.qbi_deduction, 2) == round(expected, 2)

    def test_well_below_the_threshold_is_untouched(self):
        r = self._estimate(se=60_000, w2=0)
        # Capped at 20% of taxable income, which binds at this income.
        assert r.qbi_deduction > 0


class TestQbiExcludesDeductibleHalfOfSeTax:
    """QBI is net profit less the deductible half of SE tax.

    26 CFR § 1.199A-3(b)(1)(vi): "the deductible portion of the tax on
    self-employment income under section 164(f)" is a deduction attributable
    to the trade or business for QBI, and the Form 8995 instructions list the
    "deductible part of self-employment tax" among the items QBI takes into
    account. The reduction comes before the phase-in and the taxable-income cap.
    """

    def _estimate(self, se, w2, status):
        if status == "mfj":
            you, spouse = _earner(se=se), _earner(wages=w2)
        else:
            you, spouse = _earner(se=se, wages=w2), None
        return estimate_quarterly_tax(
            you=you, spouse=spouse, federal_estimated_paid=0,
            state_estimated_paid=0, filing_status=status, tax_year=2026,
            enable_qbi=True, current_quarter=4, income_months=12,
        )

    def test_joint_return(self):
        # Half SE = 14,129.55 / 2 = 7,064.775 (the W-2 is the spouse's).
        # QBI = 20% × (100,000 - 7,064.775) = 18,587.045. The estimate used
        # 20,000.00. Taxable income before QBI (180,735.225) is far under the
        # 403,500 threshold, and 20% of it (36,147.05) does not bind.
        r = self._estimate(100_000, 120_000, "mfj")
        assert abs(r.qbi_deduction - 18_587.045) < 0.005

    def test_single_return_uses_the_wage_reduced_half_se(self):
        # W-2 100,000 leaves 84,500 of the wage base (#1042): SE tax is
        # 84,500 × 12.4% + 92,350 × 2.9% = 13,156.15, half 6,578.075.
        # QBI = 20% × (100,000 - 6,578.075) = 18,684.385. Taxable income
        # before QBI is 177,321.925, under the 201,750 single threshold.
        r = self._estimate(100_000, 100_000, "single")
        assert abs(r.half_se_deduction - 6_578.075) < 0.005
        assert abs(r.qbi_deduction - 18_684.385) < 0.005

    def test_under_the_se_floor_the_whole_profit_qualifies(self):
        # 433 × 0.9235 = 399.88 owes no SE tax (#1046), so there is no half
        # to take off: QBI = 20% × 433 = 86.60.
        r = self._estimate(433, 100_000, "mfj")
        assert r.half_se_deduction == 0
        assert round(r.qbi_deduction, 2) == 86.60


class TestSafeHarborKeysOnPriorYearAgi:
    """The 110% rule keys on the AGI of the preceding year's return (#1044).

    26 U.S.C. § 6654(d)(1)(C)(i): 110% of the prior year's tax when "the
    adjusted gross income shown on the return of the individual for the
    preceding taxable year ... exceeds $150,000". Form 1040-ES (2026), line
    12b, says the same of the 2025 return. The estimate keyed on this year's
    projected AGI instead.
    """

    def _estimate(self, *, prior_agi, prior_tax, wages, **kw):
        # Wages only, a full year in: this year's AGI is exactly `wages`.
        return estimate_quarterly_tax(
            you=_earner(wages=wages), spouse=None, federal_estimated_paid=0,
            state_estimated_paid=0, filing_status="single", tax_year=2026,
            prior_year_federal_tax=prior_tax,
            prior_year_agi=prior_agi, current_quarter=1, income_months=12,
            **kw,
        )

    def test_income_fell_still_needs_110_pct(self):
        # The issue's first scenario: line 12b is 66,000, not 60,000. Since
        # #1073 the payment is the smaller of that and 90% of this year's tax,
        # which is the smaller here.
        r = self._estimate(prior_agi=300_000, prior_tax=60_000, wages=95_000)
        assert r.federal_agi == 95_000
        assert r.safe_harbor_multiplier == 1.10
        rap = r.federal_required_annual_payment
        assert rap["prior_year"] == pytest.approx(66_000)
        assert rap["basis"] == "current_year"
        assert r.federal_required_remaining == pytest.approx(rap["current_year"])

    def test_income_rose_still_allows_100_pct(self):
        r = self._estimate(prior_agi=90_000, prior_tax=10_000, wages=200_000)
        assert r.federal_required_remaining == pytest.approx(10_000)
        assert r.safe_harbor_multiplier == 1.00

    def test_exactly_the_threshold_is_not_over_it(self):
        # "exceeds $150,000": 150,000 itself stays at 100%.
        r = self._estimate(prior_agi=150_000, prior_tax=10_000, wages=50_000)
        assert r.safe_harbor_multiplier == 1.00

    def test_unset_prior_agi_takes_the_conservative_110_pct(self):
        r = self._estimate(prior_agi=None, prior_tax=10_000, wages=50_000)
        assert r.federal_required_annual_payment["prior_year"] == pytest.approx(11_000)
        assert r.safe_harbor_multiplier == 1.10
        assert r.prior_year_agi is None

    def test_a_zero_prior_agi_is_a_value_not_unset(self):
        r = self._estimate(prior_agi=0, prior_tax=10_000, wages=50_000)
        assert r.safe_harbor_multiplier == 1.00
        assert r.prior_year_agi == 0

    def test_california_falls_back_to_the_federal_agi(self):
        # California's 110% keys on prior-year California AGI; with none
        # entered the federal figure stands in (#1075).
        r = self._estimate(
            prior_agi=300_000, prior_tax=60_000, wages=95_000,
            prior_year_state_tax=5_000, state="CA",
        )
        assert r.state_required_annual_payment["prior_year"] == pytest.approx(5_500)
        assert r.state_safe_harbor["agi_source"] == "federal"
        assert r.state_safe_harbor["agi_used"] == 300_000

    def test_a_prior_year_state_tax_alone_reports_no_multiplier(self):
        # The multiplier on the estimate is the federal one only (#1075).
        r = self._estimate(
            prior_agi=300_000, prior_tax=0, wages=95_000,
            prior_year_state_tax=5_000, state="CA",
        )
        assert r.safe_harbor_multiplier is None
        assert r.state_required_annual_payment["prior_share"] == 1.10

    def test_no_prior_year_tax_reports_no_multiplier(self):
        # The multiplier scales line 12b, which needs a prior-year tax (#1073).
        r = estimate_quarterly_tax(
            you=_earner(wages=95_000), spouse=None, federal_estimated_paid=0,
            state_estimated_paid=0, filing_status="single", tax_year=2026,
            prior_year_agi=300_000, current_quarter=1, income_months=12,
        )
        assert r.safe_harbor_multiplier is None

    def test_a_stale_state_figure_with_no_state_reports_no_multiplier(self):
        # Moved to a state with no income tax: last year's state figure is
        # still stored, and is used nowhere, so no 110% is reported.
        r = estimate_quarterly_tax(
            you=_earner(wages=95_000), spouse=None, federal_estimated_paid=0,
            state_estimated_paid=0, filing_status="single", tax_year=2026,
            prior_year_state_tax=5_000, state="TX", current_quarter=1,
            income_months=12,
        )
        assert r.safe_harbor_multiplier is None
        assert r.state_required_annual_payment["prior_year"] is None


class TestSeparateAndHeadOfHousehold:
    """Married filing separately and head of household (#1074).

    MFS: the 110% safe harbor starts over $75,000 (§ 6654(d)(1)(C)(ii)) and
    the Additional Medicare Tax over $125,000 (§ 3101(b)(2)(B)). HoH keeps
    $150,000 and takes $200,000, (b)(2)(C). Both have their own brackets.
    """

    def _estimate(self, status, *, prior_agi=None, prior_tax=0, se_ytd=0, wages=50_000):
        return estimate_quarterly_tax(
            you=_earner(se=se_ytd, wages=wages), spouse=None, federal_estimated_paid=0,
            state_estimated_paid=0, filing_status=status, tax_year=2026,
            prior_year_federal_tax=prior_tax,
            prior_year_agi=prior_agi, current_quarter=1, income_months=12,
        )

    def test_separate_takes_110_pct_over_75_000(self):
        mfs = self._estimate("mfs", prior_agi=80_000, prior_tax=10_000)
        mfj = self._estimate("mfj", prior_agi=80_000, prior_tax=10_000)
        assert mfs.safe_harbor_multiplier == 1.10
        assert mfs.federal_required_annual_payment["prior_year"] == pytest.approx(11_000)
        assert mfj.safe_harbor_multiplier == 1.00

    def test_separate_at_exactly_75_000_is_not_over_it(self):
        r = self._estimate("mfs", prior_agi=75_000, prior_tax=10_000)
        assert r.safe_harbor_multiplier == 1.00

    def test_head_of_household_keeps_150_000(self):
        assert self._estimate("hoh", prior_agi=150_000, prior_tax=10_000).safe_harbor_multiplier == 1.00
        assert self._estimate("hoh", prior_agi=150_001, prior_tax=10_000).safe_harbor_multiplier == 1.10

    def test_the_estimate_quotes_the_threshold_and_the_label(self):
        mfs = self._estimate("mfs")
        assert mfs.safe_harbor_agi_threshold == 75_000
        assert mfs.filing_status_label == "Married filing separately"
        hoh = self._estimate("hoh")
        assert hoh.safe_harbor_agi_threshold == 150_000
        assert hoh.filing_status_label == "Head of household"
        assert self._estimate("mfj").filing_status_label == "Married filing jointly"

    def test_additional_medicare_thresholds(self):
        # SE 300,000 a year: 300,000 × 0.9235 = 277,050 of earnings.
        # MFS: (277,050 − 125,000) × 0.009 = 1,368.45.
        # HoH: (277,050 − 200,000) × 0.009 = 693.45, the single figure.
        mfs = self._estimate("mfs", se_ytd=300_000, wages=0)
        hoh = self._estimate("hoh", se_ytd=300_000, wages=0)
        assert round(mfs.additional_medicare_tax, 2) == 1368.45
        assert round(hoh.additional_medicare_tax, 2) == 693.45

    def test_separate_brackets_end_at_their_own_37_pct_line(self):
        # 2026 MFS, AGI 500,000: taxable 483,900 after 16,100.
        # 12,400 × 10% = 1,240; 38,000 × 12% = 4,560; 55,300 × 22% = 12,166;
        # 96,075 × 24% = 23,058; 54,450 × 32% = 17,424;
        # 128,125 × 35% = 44,843.75; 99,550 × 37% = 36,833.50.
        # Total 140,125.25. Single stops at 35% up to 640,600: 138,134.25.
        taxable, std_ded, tax = compute_federal_tax(500_000, "mfs", 2026)
        assert std_ded == 16_100
        assert taxable == 483_900
        assert round(tax, 2) == 140125.25
        assert round(compute_federal_tax(500_000, "single", 2026)[2], 2) == 138134.25

    def test_head_of_household_brackets_and_deduction(self):
        # 2026 HoH, AGI 80,000: taxable 55,850 after 24,150.
        # 17,700 × 10% = 1,770; 38,150 × 12% = 4,578. Total 6,348.
        taxable, std_ded, tax = compute_federal_tax(80_000, "hoh", 2026)
        assert std_ded == 24_150
        assert taxable == 55_850
        assert round(tax, 2) == 6348.00


class TestRequiredRemainingSubtractsEstimatedPayments:
    """What is still required is after estimated payments (#1045).

    Wages of 400,000 put 90% of this year's tax above the prior-year figures,
    so the prior-year side of the required annual payment is the one in force.
    """

    def _estimate(self):
        return estimate_quarterly_tax(
            you=_earner(wages=400_000), spouse=None, federal_estimated_paid=15_000,
            state_estimated_paid=3_000, filing_status="single", tax_year=2026,
            prior_year_federal_tax=20_000,
            prior_year_state_tax=4_000, prior_year_agi=100_000,
            current_quarter=4, income_months=12, state="CA",
        )

    def test_the_issue_scenario(self):
        # Q4, prior-year tax 20,000 at 100%, 15,000 paid: 5,000 left, all of
        # it due this quarter. Net due read 20,000.
        r = self._estimate()
        assert r.federal_required_remaining == pytest.approx(5_000)
        assert r.federal_quarterly_amount == pytest.approx(5_000)

    def test_state_required_remaining_too(self):
        r = self._estimate()
        assert r.state_required_remaining == pytest.approx(1_000)
        assert r.state_quarterly_amount == pytest.approx(1_000)

    def test_the_quarterly_figure_is_unchanged_mid_year(self):
        # Q2: 50% of 20,000 is 10,000 cumulative; 6,000 paid leaves 4,000 this
        # quarter, while 14,000 remains for the year.
        r = estimate_quarterly_tax(
            you=_earner(wages=400_000), spouse=None, federal_estimated_paid=6_000,
            state_estimated_paid=0, filing_status="single", tax_year=2026,
            prior_year_federal_tax=20_000,
            prior_year_agi=100_000, current_quarter=2, income_months=12,
        )
        assert r.federal_quarterly_amount == pytest.approx(4_000)
        assert r.federal_required_remaining == pytest.approx(14_000)

    def test_overpaid_floors_at_zero(self):
        r = estimate_quarterly_tax(
            you=_earner(wages=400_000), spouse=None, federal_estimated_paid=25_000,
            state_estimated_paid=0, filing_status="single", tax_year=2026,
            prior_year_federal_tax=20_000,
            prior_year_agi=100_000, current_quarter=4, income_months=12,
        )
        assert r.federal_required_remaining == 0
        assert r.federal_quarterly_amount == 0


# A flat 20% federal rate with no standard deduction, so wages of 100,000 are a
# tax of exactly 20,000: no SE tax, and single wages stay under the Additional
# Medicare threshold.
_FLAT_20 = TaxConfig(
    filing_status="single", federal_brackets=[[0, 0.20]],
    federal_standard_deduction=0,
)


def _flat(*, wages=100_000, fed_wh=0, **kw):
    args = dict(
        you=_earner(wages=wages, fed_wh=fed_wh), spouse=None, federal_estimated_paid=0,
        state_estimated_paid=0, filing_status="single", tax_year=2026,
        current_quarter=1, income_months=12, config=_FLAT_20,
    )
    args.update(kw)
    return estimate_quarterly_tax(**args)


class TestRequiredAnnualPayment:
    """The required annual payment is the smaller of two figures (#1073).

    26 U.S.C. § 6654(d)(1)(B): "the lesser of (i) 90 percent of the tax shown
    on the return for the taxable year ... or (ii) 100 percent of the tax shown
    on the return of the individual for the preceding taxable year", at 110%
    under (d)(1)(C). Form 1040-ES (2026), lines 12a-12c; Form 2210 (2025),
    Part I line 9. The two methods the estimate had before it each used one
    side only.
    """

    def test_safe_harbor_when_income_fell_takes_90_pct(self):
        # Prior-year tax 40,000 on AGI over 150,000: 110% is 44,000. This
        # year's tax is 20,000, so 90% is 18,000, the smaller.
        r = _flat(prior_year_federal_tax=40_000, prior_year_agi=160_000)
        assert r.federal_total_liability == pytest.approx(20_000)
        assert r.federal_quarterly_amount == pytest.approx(4_500)
        assert r.federal_required_remaining == pytest.approx(18_000)
        assert r.federal_required_annual_payment == {
            "amount": pytest.approx(18_000), "basis": "current_year",
            "current_year": pytest.approx(18_000),
            "prior_year": pytest.approx(44_000),
            "current_share": 0.9, "prior_share": 1.10,
            "prior_year_excluded": False,
        }

    def test_safe_harbor_takes_the_prior_year_when_smaller(self):
        r = _flat(prior_year_federal_tax=15_000, prior_year_agi=100_000)
        assert r.federal_required_annual_payment["amount"] == pytest.approx(15_000)
        assert r.federal_required_annual_payment["basis"] == "prior_year"
        assert r.federal_quarterly_amount == pytest.approx(3_750)
        assert r.federal_required_remaining == pytest.approx(15_000)

    def test_no_prior_year_tax_entered_takes_90_pct_alone(self):
        r = _flat(prior_year_agi=100_000)
        assert r.federal_required_annual_payment == {
            "amount": pytest.approx(18_000), "basis": "current_year",
            "current_year": pytest.approx(18_000), "prior_year": None,
            "current_share": 0.9, "prior_share": None,
            "prior_year_excluded": False,
        }
        assert r.safe_harbor_multiplier is None
        assert r.federal_quarterly_amount == pytest.approx(4_500)

    def test_safe_harbor_installment_is_after_withholding(self):
        # 1040-ES line 14a: 12c less withholding, a quarter of it now.
        r = _flat(fed_wh=6_000)
        assert r.federal_quarterly_amount == pytest.approx((18_000 - 6_000) / 4)
        assert r.federal_required_remaining == pytest.approx(12_000)

    def test_annualized_steady_income_q1_is_90_pct_of_a_quarter(self):
        # Q1 with a quarter of a 100,000 year earned: the annualized tax is
        # 20,000, and 22.5% of it (Schedule AI line 21) is 4,500, as is 25% of
        # the 18,000 required annual payment (line 24). The page asked 5,000.
        r = _flat(wages=25_000, income_months=3)
        assert r.federal_total_liability == pytest.approx(20_000)
        assert r.federal_quarterly_amount == pytest.approx(4_500)
        # Net due stays the projected balance at filing.
        assert r.federal_net_due == pytest.approx(20_000)

    def test_annualized_takes_the_prior_year_side_when_smaller(self):
        # Prior-year tax 12,000 at 100%: the regular installment is 3,000,
        # under the annualized 4,500.
        r = _flat(prior_year_federal_tax=12_000, prior_year_agi=100_000)
        assert r.federal_required_annual_payment["basis"] == "prior_year"
        assert r.safe_harbor_multiplier == 1.00
        assert r.federal_quarterly_amount == pytest.approx(3_000)

    def test_annualized_q2_is_cumulative(self):
        # Through Q2: the smaller of 45% of 20,000 and 50% of 12,000, less
        # the 3,000 already paid.
        r = _flat(prior_year_federal_tax=12_000, prior_year_agi=100_000,
                  current_quarter=2, federal_estimated_paid=3_000)
        assert r.federal_quarterly_amount == pytest.approx(3_000)
        assert r.federal_net_due == pytest.approx(17_000)

    def test_annualized_withholding_counts_a_quarter_per_due_date(self):
        # § 6654(g)(1); Form 2210 (2025) instructions, Part III line 11. Two
        # due dates in, half the 8,000 withheld counts against 9,000.
        r = _flat(current_quarter=2, fed_wh=8_000)
        assert r.federal_quarterly_amount == pytest.approx(5_000)

    def test_the_state_target_takes_the_smaller_side_too(self):
        # California, Q1: 30% of a 1,000 prior-year state tax at 100%.
        r = _flat(state="CA", prior_year_state_tax=1_000, prior_year_agi=100_000)
        assert r.state_required_annual_payment["basis"] == "prior_year"
        assert r.state_required_annual_payment["amount"] == pytest.approx(1_000)
        assert r.state_quarterly_amount == pytest.approx(300)

    def test_the_state_without_a_prior_year_figure_takes_90_pct(self):
        r = _flat(state="CA")
        state_rap = r.state_required_annual_payment
        assert state_rap["basis"] == "current_year"
        assert state_rap["amount"] == pytest.approx(0.90 * r.state_tax)
        assert r.state_quarterly_amount == pytest.approx(
            0.90 * r.state_tax * 0.30, abs=0.01,
        )


class TestBothDueFigures:
    """The estimate returns both due figures, with no method to pick one.

    With no prior-year tax the required annual payment is 90% of this year's
    tax, so what is still required and the balance at filing come apart.
    """

    def test_required_remaining_and_net_due_differ(self):
        # Federal tax 20,000: 90% is 18,000. Withheld 6,000, paid 2,000.
        r = _flat(fed_wh=6_000, federal_estimated_paid=2_000)
        assert r.federal_required_remaining == pytest.approx(18_000 - 6_000 - 2_000)
        assert r.federal_net_due == pytest.approx(20_000 - 6_000 - 2_000)

    def test_the_state_has_both_too(self):
        r = _flat(state="CA", state_estimated_paid=100)
        assert r.state_required_remaining == pytest.approx(0.90 * r.state_tax - 100)
        assert r.state_net_due == pytest.approx(r.state_tax - 100)

    def test_both_floor_at_zero(self):
        r = _flat(federal_estimated_paid=25_000)
        assert r.federal_required_remaining == 0
        assert r.federal_net_due == 0

    def test_there_is_no_method(self):
        assert not hasattr(_flat(), "method")
        with pytest.raises(TypeError):
            _flat(method="safe_harbor")


class TestScheduleAiInstallments:
    """Form 2210 (2025) Schedule AI lines 21-27, column by column."""

    def test_recapture_follows_lines_23_to_27(self):
        # Regular installment 10,000 a column (line 24). Column (b) recaptures
        # column (a)'s saving: line 26 is 10,000 + 8,000 = 18,000.
        assert annualized_installments(
            [2_000, 30_000, 31_000, 36_000], [10_000] * 4,
        ) == pytest.approx([2_000, 18_000, 10_000, 6_000])

    def test_a_falling_annualized_tax_owes_nothing_more(self):
        assert annualized_installments(
            [10_000, 5_000], [10_000, 10_000],
        ) == pytest.approx([10_000, 0])

    @pytest.mark.parametrize("cumulative,current_share,prior", [
        ((0.25, 0.50, 0.75, 1.00), 0.90, 0),
        ((0.25, 0.50, 0.75, 1.00), 0.90, 30_000),
        ((0.30, 0.70, 0.70, 1.00), 0.90, 0),
        ((0.25, 0.50, 0.75, 1.00), 0.70, 0),
    ])
    def test_earlier_columns_own_income_cannot_move_the_current_quarter(
        self, cumulative, current_share, prior,
    ):
        # #1126: a slow first half (earlier columns' annualized tax well under
        # the current one) and a front-loaded one both land on the regular
        # installment, because the required annual payment rests on the
        # current column's own projection.
        current_tax = 40_000
        rap = tax.required_annual_payment(
            current_tax, prior, 1.10 if prior else None, current_share,
        )["amount"]
        for earlier in ([0], [5_000, 0], [90_000], [90_000, 70_000]):
            shares = list(cumulative[:len(earlier) + 1])
            regular = [
                (s - (shares[i - 1] if i else 0.0)) * rap for i, s in enumerate(shares)
            ]
            pcts = applicable_percentages(shares, current_share)
            line_21 = [p * t for p, t in zip(pcts, [*earlier, current_tax])]
            assert sum(annualized_installments(line_21, regular)) == pytest.approx(
                shares[-1] * rap,
            )

    @pytest.mark.parametrize("quarter", [2, 3])
    def test_the_estimate_asks_the_regular_installment_in_a_70_pct_state(self, quarter):
        # The claim above rests on estimate_quarterly_tax building the required
        # annual payment and Schedule AI's percentages from one share and one tax.
        r = _flat(state="CO", current_quarter=quarter)
        assert r.state_required_annual_payment["current_share"] == 0.70
        share = (0.25, 0.50, 0.75)[quarter - 1]
        assert r.state_quarterly_amount == pytest.approx(
            share * r.state_required_annual_payment["amount"], abs=0.01,
        )
        assert r.federal_quarterly_amount == pytest.approx(
            share * r.federal_required_annual_payment["amount"], abs=0.01,
        )

    def test_federal_applicable_percentages_are_the_statute(self):
        # § 6654(d)(2)(C)(ii): 22.5, 45, 67.5 and 90 percent.
        assert applicable_percentages((0.25, 0.50, 0.75, 1.00)) == pytest.approx(
            [0.225, 0.45, 0.675, 0.90],
        )


@pytest.fixture
def colorado_without_a_rule(monkeypatch):
    """The bundled data with Colorado's own safe-harbor rule taken out.

    Every bundled state has a rule, so a state with rates and no rule has to be
    made. Colorado is a 70% state, so its rule left in would change every
    figure the pin below checks.
    """
    raw = copy.deepcopy(json.loads(tax_data.DATA_PATH.read_text(encoding="utf-8")))
    del raw["states"]["CO"]["safe_harbor"]
    raw["omitted_safe_harbor"]["CO"] = "Not confirmed for this test."
    rates = tax_data.TaxRates(raw)
    monkeypatch.setattr(tax, "load_tax_rates", lambda: rates)
    return rates


class TestNoBundledRuleKeepsTodaysNumbers:
    """A state with rates and no bundled rule takes the federal rule (#1075).

    Pinned against the estimate before the state rules were read: 90% of this
    year's state tax against 110% of last year's (prior-year AGI 160,000).
    """

    def _estimate(self):
        return estimate_quarterly_tax(
            you=_earner(se=40_000), spouse=None, federal_estimated_paid=0,
            state_estimated_paid=500, filing_status="single", tax_year=2026,
            prior_year_federal_tax=12_000,
            prior_year_state_tax=3_000, prior_year_agi=160_000,
            current_quarter=2, income_months=5, state="CO",
        )

    def test_the_state_figures_are_unchanged(self, colorado_without_a_rule):
        r = self._estimate()
        assert r.state_tax == pytest.approx(3217.183904)
        rap = r.state_required_annual_payment
        assert rap["amount"] == pytest.approx(2895.4655136)
        assert rap["basis"] == "current_year"
        assert rap["current_year"] == pytest.approx(2895.4655136)
        assert rap["prior_year"] == pytest.approx(3300)
        assert r.state_quarterly_amount == pytest.approx(947.73)
        assert r.state_required_remaining == pytest.approx(2395.4655136)
        assert r.state_net_due == pytest.approx(2717.183904)
        assert r.safe_harbor_multiplier == 1.10

    def test_the_estimate_says_the_federal_rule_was_applied(self, colorado_without_a_rule):
        ssh = self._estimate().state_safe_harbor
        assert ssh["bundled"] is False
        assert ssh["provenance"] is None
        assert ssh["omitted_reason"] == "Not confirmed for this test."
        assert ssh["current_year_share"] == 0.90
        assert ssh["has_prior_year_option"] is True
        assert ssh["prior_year_share"] == 1.00
        assert ssh["higher_share"] == 1.10
        assert ssh["higher_when_agi_over"] == 150_000
        assert ssh["agi_basis"] == "federal"
        assert ssh["agi_source"] == "federal"
        assert ssh["agi_used"] == 160_000
        assert ssh["agi_assumed"] is False
        assert ssh["excluded_when_current_agi_at_least"] is None


class TestSharesOnTheRequiredAnnualPayment:
    """`required_annual_payment` takes each jurisdiction's shares (#1075)."""

    def test_a_70_pct_state(self):
        rap = tax.required_annual_payment(10_000, 8_000, 1.00, 0.70)
        assert rap == {
            "amount": pytest.approx(7_000), "basis": "current_year",
            "current_year": pytest.approx(7_000), "prior_year": pytest.approx(8_000),
            "current_share": 0.70, "prior_share": 1.00,
            "prior_year_excluded": False,
        }

    def test_no_prior_share_skips_the_prior_year_side(self):
        rap = tax.required_annual_payment(10_000, 1_000, None)
        assert rap["prior_year"] is None
        assert rap["prior_share"] is None
        assert rap["amount"] == pytest.approx(9_000)
        assert rap["current_share"] == 0.90

    def test_the_exclusion_is_echoed(self):
        rap = tax.required_annual_payment(10_000, 1_000, None, prior_year_excluded=True)
        assert rap["prior_year_excluded"] is True
        assert rap["prior_year"] is None

    def test_70_pct_applicable_percentages(self):
        assert applicable_percentages((0.25, 0.50, 0.75, 1.00), 0.70) == pytest.approx(
            [0.175, 0.35, 0.525, 0.70],
        )

    def test_schedule_ai_line_20_takes_the_share(self):
        # Tax 4,400 and a regular installment of 990 (a 3,960 payment): at a
        # 70% share line 21 is 17.5% of 4,400 = 770, the smaller.
        assert tax._cumulative_required(
            4_400, 3_960, (0.25, 0.50, 0.75, 1.00), 1, 0.70,
        ) == pytest.approx(770)
        assert tax._cumulative_required(
            4_400, 3_960, (0.25, 0.50, 0.75, 1.00), 1,
        ) == pytest.approx(990)


def _rule(current=0.90, prior=None):
    return tax_data.SafeHarborRule(
        requested_year=2026, year=2026, source="test", source_url="",
        verified_on="2026-12-05", notes="", current_year_share=current,
        prior_year=prior,
    )


def _four(single, mfs):
    return {"single": single, "mfj": single, "mfs": mfs, "hoh": single}


_NO_TIER = tax_data.PriorYearRule(
    share=1.00, higher_share=None, higher_when_agi_over=None, agi_basis=None,
    excluded_when_current_agi_at_least=None,
)


def _tiered(basis, excluded=None):
    return tax_data.PriorYearRule(
        share=1.00, higher_share=1.10,
        higher_when_agi_over=_four(150_000, 75_000), agi_basis=basis,
        excluded_when_current_agi_at_least=excluded,
    )


def _ssh(rule, status="single", *, state_tax=5_000, agi=None, state_agi=None,
         current_agi=100_000):
    return tax.state_safe_harbor(
        rule, status, prior_year_state_tax=state_tax, prior_year_agi=agi,
        prior_year_state_agi=state_agi, current_state_agi=current_agi,
    )


class TestStateSafeHarbor:
    """`state_safe_harbor()`, branch by branch as Design numbers them (#1075)."""

    def test_no_rule_is_the_federal_rule(self):
        s = _ssh(None, agi=200_000)
        assert (s.rule, s.current_share, s.prior_share) == (None, 0.90, 1.10)
        assert (s.agi_used, s.agi_source, s.agi_assumed) == (200_000, "federal", False)
        assert s.prior_year_excluded is False

    def test_no_rule_and_no_agi_assumes_110_pct(self):
        s = _ssh(None)
        assert s.prior_share == 1.10
        assert s.agi_assumed is True

    def test_no_rule_and_no_prior_year_tax(self):
        s = _ssh(None, state_tax=0)
        assert s.prior_share is None
        assert s.agi_assumed is False

    def test_no_prior_year_option(self):
        s = _ssh(_rule(0.70), agi=200_000)
        assert (s.current_share, s.prior_share) == (0.70, None)
        assert (s.agi_used, s.agi_source, s.agi_assumed) == (None, None, False)

    def test_no_prior_year_tax_entered(self):
        s = _ssh(_rule(prior=_tiered("federal")), state_tax=0)
        assert s.prior_share is None
        assert s.agi_assumed is False

    def test_exclusion_at_the_threshold_applies(self):
        rule = _rule(prior=_tiered("state", _four(1_000_000, 500_000)))
        s = _ssh(rule, current_agi=1_000_000, agi=100_000)
        assert s.prior_share is None
        assert s.prior_year_excluded is True
        assert (s.agi_used, s.agi_source) == (None, None)
        below = _ssh(rule, current_agi=999_999, agi=100_000)
        assert below.prior_share == 1.00
        assert below.prior_year_excluded is False

    def test_exclusion_keys_on_the_status(self):
        rule = _rule(prior=_tiered("state", _four(1_000_000, 500_000)))
        assert _ssh(rule, "mfs", current_agi=500_000).prior_year_excluded is True
        assert _ssh(rule, "mfj", current_agi=500_000).prior_year_excluded is False

    def test_no_prior_year_tax_means_nothing_was_excluded(self):
        rule = _rule(prior=_tiered("state", _four(1_000_000, 500_000)))
        s = _ssh(rule, state_tax=0, current_agi=2_000_000)
        assert s.prior_year_excluded is False

    def test_no_tier_reads_no_agi(self):
        s = _ssh(_rule(0.70, _NO_TIER), agi=200_000)
        assert s.prior_share == 1.00
        assert (s.agi_used, s.agi_source, s.agi_assumed) == (None, None, False)

    def test_federal_basis_ignores_the_state_agi(self):
        s = _ssh(_rule(prior=_tiered("federal")), agi=100_000, state_agi=200_000)
        assert s.prior_share == 1.00
        assert (s.agi_used, s.agi_source) == (100_000, "federal")

    def test_state_basis_reads_the_state_agi(self):
        s = _ssh(_rule(prior=_tiered("state")), agi=100_000, state_agi=200_000)
        assert s.prior_share == 1.10
        assert (s.agi_used, s.agi_source) == (200_000, "state")

    def test_state_basis_falls_back_to_the_federal_agi(self):
        s = _ssh(_rule(prior=_tiered("state")), agi=100_000)
        assert s.prior_share == 1.00
        assert (s.agi_used, s.agi_source, s.agi_assumed) == (100_000, "federal", False)

    def test_no_agi_on_either_basis_takes_the_higher_share(self):
        for basis in ("federal", "state"):
            s = _ssh(_rule(prior=_tiered(basis)))
            assert s.prior_share == 1.10
            assert (s.agi_used, s.agi_source, s.agi_assumed) == (None, None, True)

    @pytest.mark.parametrize("status, agi, share", [
        ("single", 150_000, 1.00), ("single", 150_001, 1.10),
        ("mfs", 75_000, 1.00), ("mfs", 75_001, 1.10),
    ])
    def test_over_is_strictly_greater(self, status, agi, share):
        assert _ssh(_rule(prior=_tiered("federal")), status, agi=agi).prior_share == share


def _state_estimate(state, *, wages=100_000, **kw):
    args = dict(
        you=_earner(wages=wages), spouse=None, federal_estimated_paid=0,
        state_estimated_paid=0, filing_status="single", tax_year=2026,
        current_quarter=1, income_months=12,
        state=state,
    )
    args.update(kw)
    return estimate_quarterly_tax(**args)


class TestStateRulesInTheEstimate:
    """Each bundled state's own rule, end to end (#1075)."""

    def test_california_high_income_loses_the_prior_year_option(self):
        # Projected California AGI 1,200,000 is at least 1,000,000, so the
        # prior-year side is removed and 90% of this year's tax stands.
        r = _state_estimate("CA", wages=1_200_000, prior_year_state_tax=5_000,
                            prior_year_agi=100_000)
        rap = r.state_required_annual_payment
        assert rap["prior_year"] is None
        assert rap["prior_share"] is None
        assert rap["prior_year_excluded"] is True
        assert rap["basis"] == "current_year"
        assert rap["amount"] == pytest.approx(0.90 * r.state_tax)
        ssh = r.state_safe_harbor
        assert ssh["bundled"] is True
        assert ssh["excluded_when_current_agi_at_least"] == 1_000_000
        assert ssh["provenance"]["year"] == 2026
        assert "540-ES" in ssh["provenance"]["source"]

    @pytest.mark.parametrize("state_agi, federal_agi, share", [
        (150_000, 400_000, 1.00), (150_001, 100_000, 1.10),
    ])
    def test_california_110_pct_keys_on_california_agi(self, state_agi, federal_agi, share):
        # The federal AGI says the opposite of the state AGI on each side of
        # the line, so only the state figure gives these answers.
        r = _state_estimate("CA", prior_year_state_tax=1_000,
                            prior_year_agi=federal_agi,
                            prior_year_state_agi=state_agi)
        rap = r.state_required_annual_payment
        assert rap["prior_share"] == share
        assert rap["prior_year"] == pytest.approx(1_000 * share)
        assert rap["basis"] == "prior_year"
        assert r.state_safe_harbor["agi_source"] == "state"
        assert r.state_safe_harbor["agi_used"] == state_agi

    def test_a_70_pct_state_safe_harbor(self):
        # Colorado starts from federal taxable income. Flat 20% federal with no
        # standard deduction: taxable 100,000, Colorado tax 4.4% = 4,400.
        # 70% is 3,080, a quarter of it 770.
        r = _state_estimate("CO", config=_FLAT_20)
        assert r.state_tax == pytest.approx(4_400)
        rap = r.state_required_annual_payment
        assert rap["current_share"] == 0.70
        assert rap["amount"] == pytest.approx(3_080)
        assert r.state_quarterly_amount == pytest.approx(770)
        assert r.state_required_remaining == pytest.approx(3_080)
        assert r.state_safe_harbor["current_year_share"] == 0.70

    def test_a_70_pct_state_through_q2(self):
        # 25,000 over five months annualizes to 60,000: Colorado tax 2,640,
        # 70% is 1,848. Through Q2, line 21 is 17.5% and 35% of 2,640 (462,
        # 924), line 24 a quarter of 1,848 each (462): 462 + 462 = 924.
        r = _state_estimate("CO", wages=25_000,
                            income_months=5, current_quarter=2, config=_FLAT_20)
        assert r.state_tax == pytest.approx(2_640)
        assert r.state_required_annual_payment["amount"] == pytest.approx(1_848)
        assert r.state_quarterly_amount == pytest.approx(924)

    def test_georgia_with_no_agi_entered_still_has_its_prior_year_side(self):
        # No higher tier: 100% of 5,000, compared with 70% of this year's tax.
        r = _state_estimate("GA", wages=200_000, prior_year_state_tax=5_000)
        rap = r.state_required_annual_payment
        assert rap["prior_share"] == 1.00
        assert rap["amount"] == pytest.approx(min(0.70 * r.state_tax, 5_000))
        assert rap["basis"] == "prior_year"
        assert r.state_safe_harbor["agi_assumed"] is False
        assert r.state_safe_harbor["higher_share"] is None

    def test_the_rule_is_described_before_anything_is_entered(self):
        ssh = _state_estimate("CO").state_safe_harbor
        assert ssh["has_prior_year_option"] is True
        assert ssh["prior_year_share"] == 1.00
        assert ssh["higher_share"] == 1.10
        assert ssh["higher_when_agi_over"] == 150_000
        assert ssh["agi_basis"] == "federal"
        assert ssh["omitted_reason"] == ""

    def test_mfs_quotes_its_own_state_threshold(self):
        assert _state_estimate("CO", filing_status="mfs").state_safe_harbor[
            "higher_when_agi_over"] == 75_000

    @pytest.mark.parametrize("state", ["", "TX", "NY"])
    def test_no_computed_state_has_no_rule(self, state):
        assert _state_estimate(state).state_safe_harbor is None

    def test_an_existing_mfj_case_is_unchanged(self):
        # Edge case "stored status from before the change": the federal side.
        r = _flat(prior_year_federal_tax=15_000,
                  prior_year_agi=100_000, filing_status="mfj")
        assert r.federal_required_annual_payment["amount"] == pytest.approx(15_000)
        assert r.safe_harbor_multiplier == 1.00
