"""Estimated quarterly tax calculator.

Pure calculation module for federal and state estimated tax payments. No network
calls, no external APIs.

Rate data is **not** in this file. It lives in ``data/tax_rates.json`` behind
:mod:`istota.money.core.tax_data`, where each year carries the document it was
transcribed from and the date it was last verified. It used to be module-level
dicts here, and the 2026 rows were byte-for-byte copies of 2025 — so the page
produced 2026 estimates from 2025 law with nothing in the interface able to say
so. The constants that remain below are the ones that are *statutory rather than
indexed* (they do not change each January) or are pure calculation policy.
"""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from istota.money.core.models import EarnerInputs, QuarterlyTaxEstimate, TaxConfig
from istota.money.core.tax_data import (
    DEFAULT_INSTALLMENT_SCHEDULE,
    SafeHarborRule,
    YearRates,
    load_tax_rates,
)


# =============================================================================
# Statutory / policy constants
#
# Everything that gets indexed for inflation — brackets, standard deductions,
# the wage base, QBI thresholds — lives in data/tax_rates.json. These are the
# figures that do not.
# =============================================================================

# FICA rates. Statutory, unchanged since 1990. Used only as a fallback when a
# resolved year carries no payroll block.
SS_RATE = 0.124
MEDICARE_RATE = 0.029
SE_TAXABLE_FRACTION = 0.9235

# Net earnings from self-employment under $400 are not self-employment income,
# so they owe no SE tax (26 U.S.C. § 1402(b)(2); Schedule SE line 4c). Statutory
# and never indexed.
SE_MINIMUM_NET_EARNINGS = 400

# Additional Medicare Tax (§ 3101(b)(2)). Statutory and explicitly NOT indexed —
# the thresholds have been $250k/$200k since 2013. Separate returns take half
# the joint figure, (b)(2)(B); every other return $200k, (b)(2)(C).
ADDITIONAL_MEDICARE_RATE = 0.009
ADDITIONAL_MEDICARE_THRESHOLD: dict[str, float] = {
    "single": 200_000,
    "mfj": 250_000,
    "mfs": 125_000,
    "hoh": 200_000,
}

# Safe harbor: 110% of the prior year's tax, not 100%, when the AGI on the
# prior year's return exceeds this (26 U.S.C. § 6654(d)(1)(C)(i); Form 1040-ES
# 2026, line 12b); $75,000 for married filing separately, (C)(ii). The status
# is this year's, applied to last year's AGI (Form 1040-ES 2026, p. 1).
SAFE_HARBOR_AGI_THRESHOLD: dict[str, float] = {
    "single": 150_000,
    "mfj": 150_000,
    "mfs": 75_000,
    "hoh": 150_000,
}


def safe_harbor_multiplier(prior_year_agi: float | None, filing_status: str) -> float:
    """1.10 or 1.00 of the prior year's tax, keyed on the prior year's AGI.

    An unknown prior-year AGI takes 110%, which is enough either way.
    """
    threshold = SAFE_HARBOR_AGI_THRESHOLD[filing_status]
    if prior_year_agi is None or prior_year_agi > threshold:
        return 1.10
    return 1.00


# The current-year side of the required annual payment: 90% of this year's tax
# (26 U.S.C. § 6654(d)(1)(B)(i); Form 1040-ES 2026, line 12a). It is also the
# fourth applicable percentage of the annualized installment, § 6654(d)(2)(C)(ii).
CURRENT_YEAR_SHARE = 0.90


def required_annual_payment(
    current_year_tax: float,
    prior_year_tax: float,
    prior_share: float | None,
    current_share: float = CURRENT_YEAR_SHARE,
    *,
    prior_year_excluded: bool = False,
) -> dict:
    """Form 1040-ES (2026) line 12c: the smaller of line 12a and line 12b.

    ``prior_year_tax`` of 0 is "not entered", and line 12b is then skipped, as
    the worksheet does when no return was filed for the prior year. So is a
    ``prior_share`` of None: no prior-year tax, a state with no prior-year
    option, or a high-income exclusion, which the caller names with
    ``prior_year_excluded`` because nothing here can tell the three apart. A
    plain dict so the estimate stays JSON-serializable. ``basis`` names the
    side that applied: ``current_year`` (12a) or ``prior_year`` (12b).
    """
    current_year = max(0.0, current_year_tax) * current_share
    prior_year = None
    if prior_share is not None and prior_year_tax > 0:
        prior_year = prior_year_tax * prior_share
    shares = {"current_share": current_share, "prior_share": prior_share,
              "prior_year_excluded": prior_year_excluded}
    if prior_year is not None and prior_year < current_year:
        return {"amount": prior_year, "basis": "prior_year",
                "current_year": current_year, "prior_year": prior_year, **shares}
    return {"amount": current_year, "basis": "current_year",
            "current_year": current_year, "prior_year": prior_year, **shares}


def applicable_percentages(
    cumulative: tuple[float, ...] | list[float],
    current_share: float = CURRENT_YEAR_SHARE,
) -> list[float]:
    """Schedule AI line 20: the current-year share of each cumulative share.

    For the federal 25/50/75/100 schedule at 90% that is the statute's 22.5,
    45, 67.5 and 90 percent. A state's own schedule and share take the same
    rule: 17.5, 35, 52.5 and 70 for a 70% state on equal quarters.
    """
    return [current_share * share for share in cumulative]


def annualized_installments(
    annualized: list[float], regular: list[float],
) -> list[float]:
    """Form 2210 (2025) Schedule AI lines 22-27: each column's required installment.

    ``annualized`` is line 21 per column (the applicable percentage of the
    annualized tax), ``regular`` line 24 (the column's share of the required
    annual payment). A reduction taken in one column is recaptured in the next
    through lines 25 and 26 (§ 6654(d)(2)(A)(ii)).
    """
    installments: list[float] = []
    previous_26 = 0.0
    previous_27 = 0.0
    for column, (line_21, line_24) in enumerate(zip(annualized, regular)):
        line_22 = sum(installments)
        line_23 = max(0.0, line_21 - line_22)
        line_25 = previous_26 - previous_27 if column else 0.0
        line_26 = line_24 + line_25
        line_27 = min(line_23, line_26)
        installments.append(line_27)
        previous_26, previous_27 = line_26, line_27
    return installments


def _cumulative_required(
    tax: float,
    rap: float,
    cumulative: tuple[float, ...] | list[float],
    quarter: int,
    current_share: float = CURRENT_YEAR_SHARE,
) -> float:
    """The installments required through ``quarter``, before withholding.

    Form 2210 Schedule AI: each column's installment is the smaller of the
    annualized installment and the regular installment of the required annual
    payment, with recapture. The estimate holds one period's income, so every
    earlier column is given the current period's annualized tax. The
    cumulative through a column is the larger of the earlier cumulatives and
    the smaller of its line 21 and its cumulative regular installment, and the
    current column's line 21 (the current-year share of its share of the tax)
    is never below its cumulative regular installment, since the payment is at
    most the current-year share of the same tax. So the result is the regular
    installment whatever the earlier columns held, and giving each earlier
    column its own period's income would change nothing here (#1126). The two
    methods part only when a column's line 21 falls below its cumulative
    regular installment, which needs a required annual payment above the
    current-year share of that column's tax: the year's actual tax, looked
    back on at filing.
    """
    shares = list(cumulative[:quarter])
    regular = [
        (share - (shares[i - 1] if i else 0.0)) * rap
        for i, share in enumerate(shares)
    ]
    annualized = [pct * tax for pct in applicable_percentages(shares, current_share)]
    return sum(annualized_installments(annualized, regular))


@dataclass(frozen=True)
class StateSafeHarbor:
    """The shares a state's required annual payment is figured with (#1075).

    ``rule`` of None means no rule is bundled and the federal rule is applied
    to the state's tax. ``agi_used`` is the prior-year AGI the higher share's
    threshold was compared with, ``agi_source`` which return it came from, and
    ``agi_assumed`` that none was entered, so the higher share was taken.
    """

    rule: SafeHarborRule | None
    current_share: float
    prior_share: float | None
    prior_year_excluded: bool
    agi_used: float | None
    agi_source: str | None
    agi_assumed: bool


def _for_status(thresholds: dict[str, float] | None, filing_status: str) -> float | None:
    """A rule's threshold for one status; a status missing from the map has none."""
    if not thresholds:
        return None
    return thresholds.get(filing_status)


def state_safe_harbor(
    rule: SafeHarborRule | None,
    filing_status: str,
    *,
    prior_year_state_tax: float,
    prior_year_agi: float | None,
    prior_year_state_agi: float | None,
    current_state_agi: float,
) -> StateSafeHarbor:
    """Decide the state's shares from its bundled rule, or the federal rule.

    ``current_state_agi`` is the projected state starting income, the closest
    figure the estimate has to this year's state AGI, and is what a high-income
    exclusion of the prior-year option is measured on. "Over" is strictly
    greater and "at least" includes the boundary, as each source words it.
    """
    has_prior = prior_year_state_tax > 0
    if rule is None:
        return StateSafeHarbor(
            rule=None,
            current_share=CURRENT_YEAR_SHARE,
            prior_share=safe_harbor_multiplier(prior_year_agi, filing_status) if has_prior else None,
            prior_year_excluded=False,
            agi_used=prior_year_agi,
            agi_source="federal",
            agi_assumed=prior_year_agi is None and has_prior,
        )

    def decided(prior_share, *, excluded=False, agi_used=None, agi_source=None,
                agi_assumed=False):
        return StateSafeHarbor(
            rule=rule, current_share=rule.current_year_share,
            prior_share=prior_share, prior_year_excluded=excluded,
            agi_used=agi_used, agi_source=agi_source, agi_assumed=agi_assumed,
        )

    prior = rule.prior_year
    if prior is None or not has_prior:
        return decided(None)

    excluded_at = _for_status(prior.excluded_when_current_agi_at_least, filing_status)
    if excluded_at is not None and current_state_agi >= excluded_at:
        return decided(None, excluded=True)

    higher_over = _for_status(prior.higher_when_agi_over, filing_status)
    if prior.higher_share is None or higher_over is None:
        return decided(prior.share)

    agi, source = prior_year_agi, "federal"
    if prior.agi_basis == "state" and prior_year_state_agi is not None:
        agi, source = prior_year_state_agi, "state"
    if agi is None:
        return decided(prior.higher_share, agi_assumed=True)
    share = prior.higher_share if agi > higher_over else prior.share
    return decided(share, agi_used=agi, agi_source=source)


def _state_safe_harbor_view(
    ssh: StateSafeHarbor, filing_status: str, omitted_reason: str,
) -> dict:
    """The estimate's ``state_safe_harbor``: the rule as the page describes it.

    The rule's shares are reported whether or not a prior-year tax is entered,
    so the page can describe the rule before anything is; the shares applied
    are on the required annual payment. Unbundled, they are the federal ones.
    """
    rule = ssh.rule
    view = {
        "bundled": rule is not None,
        "provenance": build_provenance(rule, overridden=False) if rule else None,
        "current_year_share": ssh.current_share,
        "agi_source": ssh.agi_source,
        "agi_used": ssh.agi_used,
        "agi_assumed": ssh.agi_assumed,
        "omitted_reason": omitted_reason,
    }
    if rule is None:
        view.update({
            "has_prior_year_option": True,
            "prior_year_share": 1.00,
            "higher_share": 1.10,
            "higher_when_agi_over": SAFE_HARBOR_AGI_THRESHOLD[filing_status],
            "agi_basis": "federal",
            "excluded_when_current_agi_at_least": None,
        })
        return view
    prior = rule.prior_year
    view.update({
        "has_prior_year_option": prior is not None,
        "prior_year_share": prior.share if prior else None,
        "higher_share": prior.higher_share if prior else None,
        "higher_when_agi_over": _for_status(
            prior.higher_when_agi_over if prior else None, filing_status,
        ),
        "agi_basis": prior.agi_basis if prior else None,
        "excluded_when_current_agi_at_least": _for_status(
            prior.excluded_when_current_agi_at_least if prior else None, filing_status,
        ),
    })
    return view


# Federal estimated tax installment schedule: equal 25% quarters.
FED_CUMULATIVE_PCT: dict[int, float] = {1: 0.25, 2: 0.50, 3: 0.75, 4: 1.00}

# IRS annualized-income installment method (Form 2210 Schedule AI / 1040-ES).
# Each payment quarter annualizes income earned through the end of its period.
# Period end months: Q1=Mar(3), Q2=May(5), Q3=Aug(8), Q4=Dec(12). The
# annualization factor is 12 / period_months: Q1 x4, Q2 x2.4, Q3 x1.5, Q4 x1.
# (NOT even calendar quarters of 3/6/9/12 months — those over-state the Q2/Q3
# periods and under-project mid-year income.)
ANNUALIZATION_PERIOD_END_MONTH: dict[int, int] = {1: 3, 2: 5, 3: 8, 4: 12}


@dataclass(frozen=True)
class StateTaxResult:
    """A state's computed tax, or the reason there isn't one.

    ``reason`` is one of ``no_state`` (none selected), ``no_income_tax`` (one of
    the nine states that levies none), ``no_brackets`` (selectable but we ship
    no data and the user has entered no override) or ``unknown_state``. The UI
    renders a different thing for each; collapsing them to a zero renders the
    wrong thing for all four.
    """

    available: bool = False
    reason: str = ""
    name: str = ""
    taxable_income: float = 0.0
    standard_deduction: float = 0.0
    personal_exemption: float = 0.0
    tax: float = 0.0


# =============================================================================
# Pure calculation functions
# =============================================================================


def apply_brackets(
    taxable_income: float, brackets: list[tuple[float, float]]
) -> float:
    """Compute tax using progressive brackets.

    Each bracket is (threshold, rate). Income in each range is taxed at that rate.
    """
    if taxable_income <= 0:
        return 0

    tax = 0.0
    for i, (threshold, rate) in enumerate(brackets):
        if i + 1 < len(brackets):
            next_threshold = brackets[i + 1][0]
            bracket_income = min(taxable_income, next_threshold) - threshold
        else:
            bracket_income = taxable_income - threshold

        if bracket_income <= 0:
            break
        tax += bracket_income * rate

    return tax


def _resolve_brackets(
    config_brackets: list[list[float]] | None,
    year_rates: YearRates | None,
    filing_status: str,
) -> list[tuple[float, float]]:
    """Brackets from the user's override if set, otherwise the bundled data.

    An empty list is a real answer — a state with neither an override nor
    bundled data has no brackets, and the caller must report that rather than
    compute a zero liability from an empty table.
    """
    if config_brackets:
        return [(b[0], b[1]) for b in config_brackets]
    if year_rates is None:
        return []
    return year_rates.brackets(filing_status)


def federal_rates(year: int) -> YearRates | None:
    """The bundled federal rates for ``year``, carrying the year actually used."""
    return load_tax_rates().federal_year(year)


def state_rates(state: str, year: int) -> YearRates | None:
    """The bundled rates for ``state``, or None when we ship none for it.

    None covers three distinct cases the caller must keep distinct: an unset
    state, a no-tax state, and a state that is selectable but override-driven.
    """
    if not state:
        return None
    return load_tax_rates().state_year(state, year)


def build_provenance(
    rates: YearRates | SafeHarborRule | None, *, overridden: bool,
) -> dict:
    """The citation block the UI renders beside a set of figures.

    A plain dict rather than a dataclass so the estimate stays JSON-serializable
    by spreading ``__dict__`` into the API response. ``rates`` of None with
    ``overridden`` True is the ordinary case for a state we ship no data for:
    the user's own numbers are in use and there is no source to name.
    """
    if rates is None:
        return {
            "year": None,
            "requested_year": None,
            "is_fallback": False,
            "is_stale": False,
            "overridden": overridden,
            "source": "",
            "source_url": "",
            "verified_on": "",
        }
    return {
        "year": rates.year,
        "requested_year": rates.requested_year,
        "is_fallback": rates.is_fallback,
        "is_stale": rates.is_stale,
        "overridden": overridden,
        "source": rates.source,
        "source_url": rates.source_url,
        "verified_on": rates.verified_on,
    }


def installment_schedule(state: str) -> tuple[float, float, float, float]:
    """Cumulative fraction of the year's state liability due by each quarter.

    Defaults to the federal equal quarters. California's 30/40/0/30 split used
    to be applied unconditionally to every state's amounts, so any other state
    would have been given California's payment timing.
    """
    meta = load_tax_rates().state_meta(state) if state else None
    return meta.installment_schedule if meta else DEFAULT_INSTALLMENT_SCHEDULE


def _payroll_rate(override: float | None, bundled: float | None, statutory: float) -> float:
    # Override wins, then the resolved year's payroll block, then the statutory
    # constant. `or` rather than `is not None` throughout: a zero rate is
    # indistinguishable from "unset" everywhere else in this config, and a
    # genuine 0% FICA rate is not a case worth modelling.
    return (override or 0) or (bundled or 0) or statutory


def se_taxable_fraction(config: TaxConfig | None = None, year: int = 2026) -> float:
    """The share of net SE profit that counts as net earnings (Schedule SE line 4a)."""
    fed = federal_rates(year)
    payroll = fed.payroll if fed else None
    return _payroll_rate(
        config.se_taxable_fraction if config else None,
        payroll.se_taxable_fraction if payroll else None,
        SE_TAXABLE_FRACTION,
    )


def ss_wage_base(config: TaxConfig | None = None, year: int = 2026) -> float:
    """The Social Security wage base in force (Schedule SE line 7)."""
    fed = federal_rates(year)
    payroll = fed.payroll if fed else None
    return (
        (config.ss_wage_base if config else None)
        or (payroll.ss_wage_base if payroll else None)
        # Third tier, matching the rates. Without it a year block missing its
        # payroll data yields 0, and the whole Social Security portion drops —
        # a five-figure understatement reported as a normal result.
        or load_tax_rates().latest_ss_wage_base()
    )


def se_net_earnings(
    se_net_income: float,
    config: TaxConfig | None = None,
    year: int = 2026,
) -> float:
    """Net earnings from self-employment, or zero under the $400 floor.

    Schedule SE lines 2 to 4c: net profit times the taxable fraction, and
    nothing at all when that is under $400 (§ 1402(b)(2)). Farm income, church
    employee income and the optional methods are not modelled. This is the SE
    income both SE tax and the Additional Medicare Tax are charged on.
    """
    if se_net_income <= 0:
        return 0.0
    earnings = se_net_income * se_taxable_fraction(config, year)
    if earnings < SE_MINIMUM_NET_EARNINGS:
        return 0.0
    return earnings


def compute_se_tax(
    se_net_income: float,
    config: TaxConfig | None = None,
    year: int = 2026,
    w2_ss_wages: float = 0.0,
) -> tuple[float, float]:
    """Compute self-employment tax.

    Returns (se_tax, half_se_deduction).
    SE tax = 92.35% of net SE income * (SS rate + Medicare rate), and nothing
    when that is under $400. The SS portion is capped at the wage base less
    ``w2_ss_wages``, the SE person's own Social Security wages (Schedule SE
    lines 7 to 10).
    """
    taxable_se = se_net_earnings(se_net_income, config, year)
    if taxable_se <= 0:
        return 0.0, 0.0

    fed = federal_rates(year)
    payroll = fed.payroll if fed else None

    ss_rate = _payroll_rate(
        config.ss_rate if config else None,
        payroll.ss_rate if payroll else None,
        SS_RATE,
    )
    med_rate = _payroll_rate(
        config.medicare_rate if config else None,
        payroll.medicare_rate if payroll else None,
        MEDICARE_RATE,
    )
    ss_base = max(0.0, ss_wage_base(config, year) - max(0.0, w2_ss_wages))
    ss_income = min(taxable_se, ss_base)
    ss_tax = ss_income * ss_rate
    medicare_tax = taxable_se * med_rate

    se_tax = ss_tax + medicare_tax
    half_se = se_tax / 2
    return se_tax, half_se


def compute_federal_tax(
    agi: float,
    filing_status: str,
    year: int,
    qbi_deduction: float = 0,
    config: TaxConfig | None = None,
) -> tuple[float, float, float]:
    """Compute federal income tax.

    AGI should already reflect above-the-line deductions (half SE tax, etc.).
    Returns (taxable_income, standard_deduction, tax).
    """
    rates = federal_rates(year)
    if config and config.federal_standard_deduction is not None:
        std_ded = config.federal_standard_deduction
    else:
        std_ded = rates.standard_deduction(filing_status) if rates else 0
    taxable = max(0, agi - std_ded - qbi_deduction)

    brackets = _resolve_brackets(
        config.federal_brackets if config else None, rates, filing_status,
    )
    tax = apply_brackets(taxable, brackets)
    return taxable, std_ded, tax


def state_starting_income(
    starts_from: str,
    *,
    federal_agi: float,
    federal_taxable_income: float,
    gross_compensation: float,
) -> float:
    """Which federal figure a state's tax starts from.

    The one conformity knob — enough to express "this state starts from federal
    AGI and allows neither the SE nor the QBI deduction", without building a
    conformity engine. Benefit recapture, exemption phase-outs and per-state
    credits are not modeled and are named in the disclaimer.

    An unrecognised value falls back to federal AGI rather than raising: a data
    file naming a starting point this build does not know about should produce
    the common-case answer, not a broken page.
    """
    if starts_from == "federal_taxable_income":
        return federal_taxable_income
    if starts_from == "gross_compensation":
        return gross_compensation
    return federal_agi


def compute_state_tax(
    starting_income: float,
    state: str,
    filing_status: str,
    year: int,
    config: TaxConfig | None = None,
) -> StateTaxResult:
    """Compute a state's income tax, or say why it could not be computed.

    ``starting_income`` is whatever :func:`state_starting_income` resolved for
    this state's ``starts_from`` — for California, federal AGI, which already
    carries the above-the-line half-SE deduction. California does not allow the
    QBI deduction, which is why AGI rather than federal taxable income is the
    right basis for it.

    Returning "unavailable with a reason" rather than a zero is the point: a
    zero is a computed result, and a user in Texas should not be looking at a
    state tax row at all, while a user in New York mid-setup needs to be told
    their brackets are missing rather than shown a zero liability.
    """
    code = (state or "").upper()
    if not code:
        return StateTaxResult(reason="no_state")

    jurisdiction = load_tax_rates().jurisdiction(code)
    if jurisdiction is None:
        return StateTaxResult(reason="unknown_state")
    if not jurisdiction.taxes_income:
        # Checked ahead of any override: an override corrects a rate, it does
        # not license inventing a liability in a state that levies none.
        return StateTaxResult(reason="no_income_tax", name=jurisdiction.name)

    rates = state_rates(code, year)
    override_brackets = config.state_brackets if config else None
    brackets = _resolve_brackets(override_brackets, rates, filing_status)
    if not brackets:
        return StateTaxResult(reason="no_brackets", name=jurisdiction.name)

    if config and config.state_standard_deduction is not None:
        std_ded = config.state_standard_deduction
    else:
        std_ded = rates.standard_deduction(filing_status) if rates else 0
    exemption = rates.personal_exemption(filing_status) if rates else 0

    taxable = max(0, starting_income - std_ded - exemption)
    return StateTaxResult(
        available=True,
        name=jurisdiction.name,
        taxable_income=taxable,
        standard_deduction=std_ded,
        personal_exemption=exemption,
        tax=apply_brackets(taxable, brackets),
    )


def annualization_months(
    quarter: int, tax_year: int, today: date | None = None
) -> int:
    """Number of months of income to annualize from for a payment quarter.

    Defaults to the full IRS annualized-income installment period
    (``ANNUALIZATION_PERIOD_END_MONTH``: Q1=3, Q2=5, Q3=8, Q4=12). When
    ``today`` is given and falls before that period has fully elapsed, only the
    completed months are available, so we annualize from those instead. Scaling
    partial-year data as if a full period of income existed under- or
    over-projects the annual figure (the mid-year Q3 bug). Floors at 1.
    """
    period_end = ANNUALIZATION_PERIOD_END_MONTH.get(quarter, 12)
    if today is None:
        return period_end
    if today.year > tax_year:
        elapsed = 12
    elif today.year < tax_year:
        elapsed = 0
    else:
        elapsed = today.month - 1  # the current month is still in progress
    return max(1, min(period_end, elapsed))


def in_progress_month(tax_year: int, months: int, today: date) -> int | None:
    """The current month, when an annualization span ends just before it.

    None otherwise: another year, a past quarter whose span ended earlier, or
    January, which the one-month floor already counts.
    """
    if today.year != tax_year or months != today.month - 1:
        return None
    return today.month


def _project_full_year(ytd: float, months_elapsed: int, target_months: int) -> float:
    """Project a year-to-date amount to a full- or partial-year total.

    Scales ``ytd`` from the months actually elapsed up to ``target_months``
    (capped at 12). Never returns less than ``ytd`` — an annualized total can't
    be below what's already been earned while the income source is ongoing
    (the "annualized < YTD" bug). Used for W-2 wages and withholding.
    """
    if ytd <= 0 or months_elapsed <= 0:
        return max(ytd, 0.0)
    monthly = ytd / months_elapsed
    projected = monthly * min(target_months, 12)
    return max(projected, ytd)


def _earner_figures(
    earner: EarnerInputs,
    months: int,
    config: TaxConfig | None,
    tax_year: int,
) -> dict:
    """One spouse's annualized income and their own Schedule SE.

    SE income annualizes by 12 / months, a loss the same as a profit, as Form
    2210 Schedule AI annualizes all income (ISSUE-1258). W-2 wages and
    withholding project from ``months`` to the earner's own ``w2_months``,
    never below YTD. Box 3 left unset is box 1.
    """
    se_ytd = earner.se_income_ytd
    se_annualized = se_ytd * (12 / months)
    ss_wages_ytd = earner.wages if earner.ss_wages is None else earner.ss_wages
    wages_annualized = _project_full_year(earner.wages, months, earner.w2_months)
    ss_wages_annualized = _project_full_year(ss_wages_ytd, months, earner.w2_months)
    se_tax, half_se = compute_se_tax(
        se_annualized, config=config, year=tax_year, w2_ss_wages=ss_wages_annualized,
    )
    return {
        "se_income_ytd": se_ytd,
        "se_income_annualized": se_annualized,
        "se_net_earnings": se_net_earnings(se_annualized, config, tax_year),
        "se_tax": se_tax,
        "half_se_deduction": half_se,
        "wages_annualized": wages_annualized,
        "ss_wages_annualized": ss_wages_annualized,
        "ss_wage_base_left": max(0.0, ss_wage_base(config, tax_year) - ss_wages_annualized),
        # Stand-in for box 5: box 3 is box 5 capped at the wage base, and box 1
        # leaves out pre-tax deferrals box 5 includes.
        "medicare_wages": max(wages_annualized, ss_wages_annualized),
        "federal_withholding": _project_full_year(
            earner.federal_withholding, months, earner.w2_months,
        ),
        "state_withholding": _project_full_year(
            earner.state_withholding, months, earner.w2_months,
        ),
        "w2_months": earner.w2_months,
    }


def _annual_liability(
    you: EarnerInputs,
    spouse: EarnerInputs | None,
    months: int,
    *,
    filing_status: str,
    tax_year: int,
    enable_qbi: bool,
    config: TaxConfig | None,
    state_code: str,
) -> dict:
    """The year's federal and state liability from ``months`` of income.

    Schedule SE runs per earner; AGI, the Additional Medicare Tax (one
    combined threshold, Form 8959), QBI (one joint figure, so a loss nets
    against a profit) and the state's starting income run over both.
    Pennsylvania's gross compensation counts each earner's SE loss as zero.
    """
    earners = {
        "you": _earner_figures(you, months, config, tax_year),
        "spouse": None if spouse is None else _earner_figures(
            spouse, months, config, tax_year,
        ),
    }
    counted = [e for e in earners.values() if e is not None]

    se_annualized = sum(e["se_income_annualized"] for e in counted)
    wages_annualized = sum(e["wages_annualized"] for e in counted)
    se_tax = sum(e["se_tax"] for e in counted)
    half_se = sum(e["half_se_deduction"] for e in counted)

    # AGI: gross income minus above-the-line deductions (half SE is above-the-line)
    federal_agi = se_annualized + wages_annualized - half_se

    # Additional Medicare Tax: 0.9% on Medicare wages plus SE earnings over
    # the status's one threshold.
    fed_rates = federal_rates(tax_year)
    amt_threshold = (
        (fed_rates.additional_medicare_threshold(filing_status) if fed_rates else 0)
        or ADDITIONAL_MEDICARE_THRESHOLD.get(filing_status, 200_000)
    )
    amt_rate = (
        (fed_rates.payroll.additional_medicare_rate
         if fed_rates and fed_rates.payroll else 0) or ADDITIONAL_MEDICARE_RATE
    )
    medicare_earnings = sum(e["medicare_wages"] + e["se_net_earnings"] for e in counted)
    additional_medicare = max(0, medicare_earnings - amt_threshold) * amt_rate

    # QBI deduction: 20% of qualified business income, with caps and phase-out.
    # First pass: get standard deduction for the taxable income cap.
    _, fed_std_ded, _ = compute_federal_tax(
        federal_agi, filing_status, tax_year, config=config,
    )
    qbi_deduction = 0.0
    if enable_qbi and se_annualized > 0:
        # QBI is net profit less the deductible half of SE tax, before the
        # phase-in and the cap (26 CFR § 1.199A-3(b)(1)(vi)).
        qualified_business_income = max(0.0, se_annualized - half_se)
        qbi_deduction = qualified_business_income * 0.20
        # Phase-out above income thresholds. For sole props with no W-2
        # employees, QBI deduction reaches $0 above the phase-out range.
        # The phase-out range is year-keyed, not a per-status constant: OBBBA
        # widened it from 100k/50k to 150k/75k for 2026. That is a structural
        # change, and hardcoding the old range would have quietly zeroed the
        # deduction for incomes that now still qualify for part of it.
        threshold = fed_rates.qbi_threshold(filing_status) if fed_rates else 0
        phaseout = (fed_rates.qbi_phaseout_range(filing_status) if fed_rates else 0) or 50_000
        # § 199A(e)(2) measures the threshold against TAXABLE income computed
        # without regard to the QBI deduction — not AGI. Keying on AGI started
        # the phase-out a whole standard deduction of income too early ($32,200
        # MFJ for 2026), and disagreed with the cap below, which had the basis
        # right all along.
        taxable_before_qbi = max(0, federal_agi - fed_std_ded)
        if threshold > 0 and taxable_before_qbi > threshold:
            if taxable_before_qbi >= threshold + phaseout:
                qbi_deduction = 0.0
            else:
                qbi_deduction *= 1 - (taxable_before_qbi - threshold) / phaseout
        # Cap at 20% of taxable income (before QBI deduction)
        qbi_deduction = min(qbi_deduction, taxable_before_qbi * 0.20)

    fed_taxable, fed_std_ded, fed_tax = compute_federal_tax(
        federal_agi, filing_status, tax_year,
        qbi_deduction=qbi_deduction, config=config,
    )

    # State. `starts_from` picks which federal figure the state's tax is based
    # on; California takes AGI, which already carries the half-SE deduction.
    meta = load_tax_rates().state_meta(state_code) if state_code else None
    starts_from = meta.starts_from if meta else "federal_agi"
    # Pennsylvania's classes: PA-40 Line 9 adds no business loss, and one
    # spouse's loss cannot offset the other's income: each earner's counts as 0.
    gross_compensation = sum(
        e["wages_annualized"] + max(0.0, e["se_income_annualized"]) for e in counted
    )
    state_agi = state_starting_income(
        starts_from,
        federal_agi=federal_agi,
        federal_taxable_income=fed_taxable,
        gross_compensation=gross_compensation,
    )
    state_result = compute_state_tax(
        state_agi, state_code, filing_status, tax_year, config=config,
    )
    # A state we cannot compute contributes no AGI figure either — rendering
    # one beside an unavailable liability reads as a partial answer.
    if not state_result.available:
        state_agi = 0.0

    return {
        "earners": earners,
        "se_income_annualized": se_annualized,
        "wages_annualized": wages_annualized,
        "se_tax": se_tax,
        "half_se_deduction": half_se,
        "additional_medicare_tax": additional_medicare,
        "federal_agi": federal_agi,
        "qbi_deduction": qbi_deduction,
        "federal_standard_deduction": fed_std_ded,
        "federal_taxable_income": fed_taxable,
        "federal_tax": fed_tax,
        "federal_total_liability": fed_tax + se_tax + additional_medicare,
        "state_starts_from": starts_from,
        "state_agi": state_agi,
        "state_result": state_result,
    }


def estimate_quarterly_tax(
    you: EarnerInputs,
    spouse: EarnerInputs | None,
    federal_estimated_paid: float,
    state_estimated_paid: float,
    filing_status: str,
    tax_year: int,
    prior_year_federal_tax: float = 0,
    prior_year_state_tax: float = 0,
    prior_year_agi: float | None = None,
    prior_year_state_agi: float | None = None,
    enable_qbi: bool = False,
    current_quarter: int = 1,
    income_months: int | None = None,
    config: TaxConfig | None = None,
    state: str = "",
) -> QuarterlyTaxEstimate:
    """Compute estimated quarterly tax payment.

    ``you`` carries the ledger's SE income and your own W-2; ``spouse`` is
    counted only on a joint return, and is ignored on any other status.

    current_quarter is the payment quarter (1-4), not the calendar quarter.

    income_months is the number of months of income the YTD figures actually
    span. When None it defaults to the full IRS annualization period for the
    quarter (3/5/8/12). Callers that know the real date should pass the
    date-capped value from ``annualization_months(quarter, year, today)`` so a
    payment quarter whose period hasn't elapsed yet doesn't annualize partial
    data as if a full period existed.

    Each earner's ``w2_months`` is the number of months their W-2 job lasts
    this year. Their W-2 income and withholding project from income_months to
    it, and never fall below the YTD amount already earned.

    The installments work from the required annual payment: federally, the
    smaller of 90% of this year's projected tax and the prior-year tax, at 110%
    when prior_year_agi exceeds the threshold or is None (unknown); for the
    state, its own bundled rule (``state_safe_harbor``), or the federal rule
    where none is bundled. Each installment is the smaller of the annualized
    installment and the regular one, by Form 2210 Schedule AI.

    Two figures are left for the year. ``*_required_remaining`` is what the
    required annual payment still asks for after withholding and estimated
    payments, the amount that avoids an underpayment penalty.
    ``*_net_due`` is the projected balance at filing: the whole liability less
    the same payments.
    """
    from istota.money.config_store import FILING_STATUS_LABELS

    months = income_months if income_months is not None else annualization_months(
        current_quarter, tax_year
    )
    months = max(1, months)

    if filing_status != "mfj":
        spouse = None
    state_code = (state or (config.state if config else "") or "").upper()
    year = _annual_liability(
        you, spouse, months,
        filing_status=filing_status, tax_year=tax_year, enable_qbi=enable_qbi,
        config=config, state_code=state_code,
    )
    earners = year["earners"]
    counted = [e for e in earners.values() if e is not None]
    counted_inputs = [you] if spouse is None else [you, spouse]

    se_income_ytd = sum(e.se_income_ytd for e in counted_inputs)
    w2_income = sum(e.wages for e in counted_inputs)
    # The months the page explains the W-2 projection by: the shortest job
    # among the earners holding one, else yours.
    w2_months = min(
        (e.w2_months for e in counted_inputs if e.wages > 0), default=you.w2_months,
    )
    se_annualized = year["se_income_annualized"]
    w2_annualized = year["wages_annualized"]
    se_tax = year["se_tax"]
    half_se = year["half_se_deduction"]
    additional_medicare = year["additional_medicare_tax"]
    federal_agi = year["federal_agi"]
    qbi_deduction = year["qbi_deduction"]
    fed_taxable = year["federal_taxable_income"]
    fed_std_ded = year["federal_standard_deduction"]
    fed_tax = year["federal_tax"]
    federal_total_liability = year["federal_total_liability"]
    starts_from = year["state_starts_from"]
    state_agi = year["state_agi"]
    state_result = year["state_result"]
    state_tax = state_result.tax
    fed_withholding_annual = sum(e["federal_withholding"] for e in counted)
    state_withholding_annual = sum(e["state_withholding"] for e in counted)
    fed_rates = federal_rates(tax_year)
    se_frac = se_taxable_fraction(config, tax_year)
    resolved_wage_base = ss_wage_base(config, tax_year)

    quarters_remaining = max(1, 5 - current_quarter)

    # Cumulative fraction due by each quarter, indexed 1-4 to match the payment
    # quarter. Per-state: California's 30/40/0/30 used to be applied to every
    # state's amounts, so anywhere else got California's payment timing.
    state_cumulative = installment_schedule(state_code)

    # The required annual payment (#1073). The multiplier is the federal
    # rule's and applies only where a prior-year federal figure is used. A prior-year state figure counts for nothing in
    # a state that taxes no income: move from a taxing state to Texas and the
    # stale figure is still in the config. The state follows its own bundled
    # rule, or the federal rule where none is bundled (#1075).
    state_prior_year_tax = prior_year_state_tax if state_result.available else 0.0
    sh_mult: float | None = None
    if prior_year_federal_tax > 0:
        sh_mult = safe_harbor_multiplier(prior_year_agi, filing_status)
    fed_rap = required_annual_payment(
        federal_total_liability, prior_year_federal_tax, sh_mult,
    )
    state_sh_view: dict | None = None
    state_current_share = CURRENT_YEAR_SHARE
    state_rap = required_annual_payment(state_tax, 0.0, None)
    if state_result.available:
        rates = load_tax_rates()
        ssh = state_safe_harbor(
            rates.state_safe_harbor(state_code, tax_year), filing_status,
            prior_year_state_tax=state_prior_year_tax,
            prior_year_agi=prior_year_agi,
            prior_year_state_agi=prior_year_state_agi,
            current_state_agi=state_agi,
        )
        state_current_share = ssh.current_share
        state_rap = required_annual_payment(
            state_tax, state_prior_year_tax, ssh.prior_share, ssh.current_share,
            prior_year_excluded=ssh.prior_year_excluded,
        )
        state_sh_view = _state_safe_harbor_view(
            ssh, filing_status, rates.omitted_safe_harbor().get(state_code, ""),
        )

    fed_schedule = [FED_CUMULATIVE_PCT[q] for q in (1, 2, 3, 4)]
    fed_share = fed_schedule[current_quarter - 1]
    state_share = state_cumulative[current_quarter - 1]
    # Withholding counts as paid in equal parts on each due date (§ 6654(g)(1)),
    # the state's along its own schedule.
    fed_cumulative_due = max(0.0, _cumulative_required(
        federal_total_liability, fed_rap["amount"], fed_schedule,
        current_quarter,
    ) - fed_withholding_annual * fed_share)
    state_cumulative_due = max(0.0, _cumulative_required(
        state_tax, state_rap["amount"], state_cumulative, current_quarter,
        state_current_share,
    ) - state_withholding_annual * state_share)
    fed_quarterly = round(max(0, fed_cumulative_due - federal_estimated_paid), 2)
    state_quarterly = round(max(0, state_cumulative_due - state_estimated_paid), 2)

    # What the required annual payment still asks for (#1045), and the
    # projected balance at filing.
    federal_required_remaining = max(
        0, fed_rap["amount"] - fed_withholding_annual - federal_estimated_paid,
    )
    state_required_remaining = max(
        0, state_rap["amount"] - state_withholding_annual - state_estimated_paid,
    )
    federal_net_due = max(
        0,
        federal_total_liability - fed_withholding_annual - federal_estimated_paid,
    )
    state_net_due = max(
        0,
        state_tax - state_withholding_annual - state_estimated_paid,
    )

    return QuarterlyTaxEstimate(
        tax_year=tax_year,
        quarter=current_quarter,
        filing_status=filing_status,
        filing_status_label=FILING_STATUS_LABELS.get(filing_status, filing_status),
        safe_harbor_agi_threshold=SAFE_HARBOR_AGI_THRESHOLD[filing_status],
        w2_months=w2_months,
        annualization_months=months,
        annualization_period_months=annualization_months(current_quarter, tax_year),
        se_income_through=date(tax_year, months, monthrange(tax_year, months)[1]).isoformat(),
        se_income_ytd=se_income_ytd,
        se_income_annualized=se_annualized,
        w2_income=w2_income,
        w2_income_annualized=w2_annualized,
        se_tax=se_tax,
        half_se_deduction=half_se,
        additional_medicare_tax=additional_medicare,
        federal_agi=federal_agi,
        federal_standard_deduction=fed_std_ded,
        federal_taxable_income=fed_taxable,
        federal_tax=fed_tax,
        qbi_deduction=qbi_deduction,
        state_agi=state_agi,
        state_standard_deduction=state_result.standard_deduction,
        state_taxable_income=state_result.taxable_income,
        state_personal_exemption=state_result.personal_exemption,
        state_tax=state_tax,
        federal_withholding=fed_withholding_annual,
        state_withholding=state_withholding_annual,
        federal_estimated_paid=federal_estimated_paid,
        state_estimated_paid=state_estimated_paid,
        federal_total_liability=federal_total_liability,
        state_total_liability=state_tax,
        federal_net_due=federal_net_due,
        state_net_due=state_net_due,
        federal_required_remaining=federal_required_remaining,
        state_required_remaining=state_required_remaining,
        federal_quarterly_amount=fed_quarterly,
        state_quarterly_amount=state_quarterly,
        quarters_remaining=quarters_remaining,
        ss_wage_base=resolved_wage_base,
        earners=earners,
        se_taxable_fraction=se_frac,
        state_installment_schedule=list(state_cumulative),
        prior_year_agi=prior_year_agi,
        safe_harbor_multiplier=sh_mult,
        federal_required_annual_payment=fed_rap,
        state_required_annual_payment=state_rap,
        state_safe_harbor=state_sh_view,
        state=state_code,
        state_name=state_result.name,
        state_starts_from=starts_from if state_code else "",
        state_available=state_result.available,
        state_unavailable_reason=state_result.reason,
        federal_rates=build_provenance(fed_rates, overridden=bool(
            config and (config.federal_brackets or
                        config.federal_standard_deduction is not None)
        )),
        state_rates=None if not state_code else build_provenance(
            state_rates(state_code, tax_year),
            overridden=bool(config and (config.state_brackets or
                                        config.state_standard_deduction is not None)),
        ),
    )


# =============================================================================
# Config parsing
# =============================================================================


def parse_tax_config(config_path: Path) -> TaxConfig:
    """Parse tax configuration from a TOML file or TAX.md.

    The same reading of the ``[tax]`` table as ``config import``, with the
    filing status checked because the estimate indexes per-status tables.
    """
    from istota.money._config_io import read_toml_config
    from istota.money.config_store import _validate_filing_status, tax_config_from_toml_dict
    cfg = tax_config_from_toml_dict(read_toml_config(config_path))
    cfg.filing_status = _validate_filing_status(cfg.filing_status)
    return cfg


# =============================================================================
# Ledger queries
# =============================================================================


# A US return is in dollars whatever the ledger's operating_currency says.
TAX_CURRENCY = "USD"


class UnconvertedCurrencyError(ValueError):
    """SE postings the ledger records no USD rate for, so the estimate cannot count them."""


def payment_quarter_from_date(today: date, tax_year: int | None = None) -> int:
    """Determine which estimated tax payment you're making based on today's date.

    Payment quarters map to the IRS annualization periods (see
    ``ANNUALIZATION_PERIOD_END_MONTH``):

    Q1 payment due Apr 15 (annualizes Jan-Mar income)
    Q2 payment due Jun 15 (annualizes Jan-May income)
    Q3 payment due Sep 15 (annualizes Jan-Aug income)
    Q4 payment due Jan 15 next year (full year)

    The Q4 payment for tax year Y is due in *January of Y+1*, so a bare January
    date would otherwise read as Q1. Pass ``tax_year`` to disambiguate: a date
    in any calendar year after the tax year is the (possibly late) Q4 payment,
    and a date before the tax year floors at Q1. Without ``tax_year`` the date
    is interpreted within its own calendar year (legacy behavior).

    Resolve ``today`` in the user's timezone, not server UTC — on the Jun 15
    boundary a UTC clock can read Jun 16 and skip the Q2 payment due that day.
    """
    if tax_year is not None:
        if today.year > tax_year:
            return 4  # the only estimated payment falling in a later year is Q4
        if today.year < tax_year:
            return 1  # pre-paying before the tax year begins

    month, day = today.month, today.day
    if month < 4 or (month == 4 and day <= 15):
        return 1
    if month < 6 or (month == 6 and day <= 15):
        return 2
    if month < 9 or (month == 9 and day <= 15):
        return 3
    return 4


# Grouped by the posting's own currency and by what convert() made of it. A
# posting already in the target currency counts as posted, even with a price
# in another currency. convert() hands back a posting it has no rate for in
# the currency it started from, and the group finds those even when they net
# to zero, which a sum over the span would hide. BQL has no CASE. The
# statements (`ledger.converted_figures`) read the same columns.
def _converted_columns(currency: str, date_expr: str, amount: str = "weight") -> str:
    """The grouped `posted`/`converted` columns `_fold_converted_row` reads."""
    converted = f"convert({amount}, '{currency}', {date_expr})"
    return (
        f"currency(units(position)) AS posted, currency({converted}) AS converted, "
        f"sum(number(units(position))) AS posted_total, "
        f"sum(number({converted})) AS converted_total"
    )


def _fold_converted_row(row: dict, currency: str, unconverted: set[str]) -> Decimal:
    """One `_converted_columns` group in `currency`, or 0 with its currency added to `unconverted`."""
    posted = row["posted"].strip()
    converted = row["converted"].strip()
    if posted == currency:
        return Decimal(row["posted_total"].strip())
    if converted == currency:
        return Decimal(row["converted_total"].strip())
    if converted == posted:
        unconverted.add(posted)
    else:
        unconverted.add(f"{posted} priced in {converted}")
    return Decimal(0)


SE_KINDS = ("se_income", "se_expense")
# What `se_account_pattern` writes, read back: the account escaped and held
# case-sensitive, then its end or the start of a subaccount.
_PICKED_PATTERN_RE = re.compile(r"\(\?-i:(?P<escaped>.+)\)(?P<tail>\$|\(\?::\|\$\))")


def se_account_pattern(account: str, *, subtree: bool) -> str:
    """The stored SE pattern for one account, and its subaccounts with `subtree`.

    Stored patterns are wrapped as ``^(?:pattern)`` and BQL's ``~`` ignores
    case, so the name is escaped and held case-sensitive here.
    """
    tail = "(?::|$)" if subtree else "$"
    return f"(?-i:{re.escape(account)}){tail}"


def parse_se_account_pattern(pattern: str) -> tuple[str, bool] | None:
    """`(account, subtree)` for a pattern `se_account_pattern` wrote, else None."""
    found = _PICKED_PATTERN_RE.fullmatch(pattern)
    if found is None:
        return None
    escaped = found["escaped"]
    account = re.sub(r"\\(.)", r"\1", escaped)
    if re.escape(account) != escaped:
        return None
    return account, found["tail"] != "$"


def pattern_matches(pattern: str, account: str) -> bool:
    """Whether the estimate's query counts `account` under `pattern`.

    The same reading as BQL's ``account ~ '^(?:pattern)'``: `re.search` with
    case ignored.
    """
    try:
        return re.search(f"^(?:{pattern})", account, re.IGNORECASE) is not None
    except re.error:
        return False


def se_accounts_view(ledger_path: Path, config: TaxConfig, year: int) -> dict:
    """The tax ledger's accounts for one year, as the SE patterns count them.

    `accounts` is every open `Income:`/`Expenses:` account and every account
    with postings this year that a pattern matches, each with its total in USD
    (income negated, so revenue is positive), the kinds that count it, and the
    currencies it has no USD rate for. `patterns` lists, per kind, each stored
    pattern with the accounts it matches and their total. `uncounted` is the
    `Income:`/`Expenses:` accounts with postings this year that no pattern
    matches: a new account shows up as a decision rather than an omission.
    """
    from beancount.core.data import Close, Open

    from istota.money.core.bean_guard import load_ledger
    from istota.money.core.ledger import bql_regex, run_bean_query

    patterns = {
        "se_income": list(config.se_income_accounts or []),
        "se_expense": list(config.se_expense_accounts or []),
    }
    matches = ["account ~ '^(Income|Expenses):'"] + [
        f"account ~ {bql_regex('^(?:' + p + ')')}"
        for kind in SE_KINDS for p in patterns[kind]
    ]
    rows = run_bean_query(
        ledger_path,
        f"SELECT account, {_converted_columns(TAX_CURRENCY, 'date')} "
        f"WHERE ({' OR '.join(matches)}) AND year = {int(year)} "
        f"GROUP BY account, posted, converted",
    )
    totals: dict[str, Decimal] = {}
    unconverted: dict[str, set[str]] = {}
    for row in rows:
        account = row["account"].strip()
        missing = unconverted.setdefault(account, set())
        totals[account] = totals.get(account, Decimal(0)) + _fold_converted_row(row, TAX_CURRENCY, missing)
    posted = set(totals)
    # Open at some point in the year: opened before it ends, not closed before it starts.
    entries, _errors, _options = load_ledger(ledger_path)
    opened = {e.account for e in entries if isinstance(e, Open) and e.date.year <= int(year)}
    closed = {e.account for e in entries if isinstance(e, Close) and e.date.year < int(year)}
    for account in opened - closed:
        if account.startswith(("Income:", "Expenses:")):
            totals.setdefault(account, Decimal(0))

    def shown(account: str) -> Decimal:
        return -totals[account] if account.startswith("Income:") else totals[account]

    accounts = []
    for account in sorted(totals):
        counted_as = [
            kind for kind in SE_KINDS
            if any(pattern_matches(p, account) for p in patterns[kind])
        ]
        accounts.append({
            "account": account,
            "amount": float(shown(account)),
            "posted": account in posted,
            "counted_as": counted_as,
            "unconverted": sorted(unconverted.get(account, ())),
        })
    by_pattern = {}
    for kind in SE_KINDS:
        sign = -1 if kind == "se_income" else 1
        listed = []
        for pattern in patterns[kind]:
            picked = parse_se_account_pattern(pattern)
            matched = [a for a in accounts if pattern_matches(pattern, a["account"])]
            listed.append({
                "pattern": pattern,
                "account": picked[0] if picked else None,
                "subtree": picked[1] if picked else None,
                "accounts": [{"account": a["account"], "amount": a["amount"]} for a in matched],
                "amount": float(sum(
                    (sign * totals[a["account"]] for a in matched), Decimal(0),
                )),
            })
        by_pattern[kind] = listed
    uncounted = [
        {"account": a["account"], "amount": a["amount"]}
        for a in accounts
        if a["posted"] and not a["counted_as"]
        and a["account"].startswith(("Income:", "Expenses:"))
    ]
    return {"year": int(year), "accounts": accounts, "patterns": by_pattern,
            "uncounted": uncounted}


def query_se_income(
    ledger_path: Path, config: TaxConfig, through_month: int, from_month: int = 1,
) -> float:
    """Query beancount ledger for net SE income through the given month.

    ``through_month`` is the last month of the tax year to include (1-12) — e.g.
    5 includes Jan–May. Callers pass the annualization span
    (``annualization_months(...)``) so the queried income period matches the
    period the estimate annualizes from. ``from_month`` is the first month to
    include. Returns the signed net in USD: a loss is negative, so it reaches
    AGI and QBI the way a spouse's typed loss does (Schedule 1, line 3).

    A USD posting counts as posted. Any other converts on its own date, at the
    rate the ledger records for it: its cost or ``@`` price (its weight), else
    the latest ``price`` directive at or before the posting date. A posting
    with neither raises ``UnconvertedCurrencyError`` rather than being dropped
    or guessed at.
    """
    from istota.money.core.ledger import bql_regex, run_bean_query

    year = config.tax_year
    end_month = max(1, min(12, through_month))

    def total(patterns: list[str], kind: str) -> Decimal:
        # A ledger with no patterns stored matches nothing; an empty
        # disjunction would be a BQL syntax error.
        if not patterns:
            return Decimal(0)
        # Anchor with ^ to avoid matching e.g. Assets:Joint-Checking-Fidelity. The
        # group holds the anchor over an alternation in a pattern.
        matches = " OR ".join(
            f"account ~ {bql_regex('^(?:' + acct + ')')}" for acct in patterns
        )
        rows = run_bean_query(
            ledger_path,
            f"SELECT {_converted_columns(TAX_CURRENCY, 'date')} "
            f"WHERE ({matches}) "
            f"AND year = {year} AND month >= {int(from_month)} AND month <= {end_month} "
            f"GROUP BY posted, converted",
        )
        amount = Decimal(0)
        unconverted: set[str] = set()
        for row in rows:
            amount += _fold_converted_row(row, TAX_CURRENCY, unconverted)
        if unconverted:
            names = ", ".join(sorted(unconverted))
            raise UnconvertedCurrencyError(
                f"SE {kind} has postings in {names} with no {TAX_CURRENCY} rate: "
                f"no {TAX_CURRENCY} cost or @ price, and no price directive into "
                f"{TAX_CURRENCY} on or before the posting date. Add one so the "
                f"estimate can count them."
            )
        return amount

    # Income postings are credits (negative), so revenue is the negated sum. A
    # refund leaving an expense account in credit lowers expenses.
    revenue = -total(config.se_income_accounts, "income")
    expenses = total(config.se_expense_accounts, "expenses")
    return float(revenue - expenses)
