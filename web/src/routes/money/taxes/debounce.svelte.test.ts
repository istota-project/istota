import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { TaxEstimateResponse } from '$lib/money/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('$lib/money/api', async (original) => ({
  ...(await original<typeof import('$lib/money/api')>()),
  getTaxEstimate: vi.fn(),
  recalculateTaxEstimate: vi.fn(),
}));
import { getTaxEstimate, recalculateTaxEstimate } from '$lib/money/api';
import Page from './+page.svelte';

const ZERO_FIELDS = [
  'se_income_ytd',
  'se_income_annualized',
  'w2_income',
  'w2_income_annualized',
  'se_tax',
  'half_se_deduction',
  'additional_medicare_tax',
  'federal_agi',
  'federal_standard_deduction',
  'federal_taxable_income',
  'federal_tax',
  'qbi_deduction',
  'state_agi',
  'state_standard_deduction',
  'state_taxable_income',
  'state_personal_exemption',
  'state_tax',
  'federal_withholding',
  'state_withholding',
  'federal_estimated_paid',
  'state_estimated_paid',
  'federal_total_liability',
  'state_total_liability',
  'federal_net_due',
  'state_net_due',
  'federal_required_remaining',
  'state_required_remaining',
  'federal_quarterly_amount',
  'state_quarterly_amount',
  'quarters_remaining',
  'ss_wage_base',
  'se_ss_wages',
];

function estimate(): TaxEstimateResponse {
  return {
    ...Object.fromEntries(ZERO_FIELDS.map((name) => [name, 0])),
    status: 'ok',
    tax_year: 2026,
    quarter: 1,
    filing_status: 'single',
    filing_status_label: 'Single',
    safe_harbor_agi_threshold: 150_000,
    w2_months: 12,
    annualization_months: 3,
    annualization_period_months: 3,
    se_income_through: '2026-03-31',
    se_income_in_progress: null,
    se_taxable_fraction: 0.9235,
    state_installment_schedule: [],
    state: '',
    state_name: '',
    state_starts_from: '',
    state_available: false,
    state_unavailable_reason: 'no_state',
    federal_rates: {
      year: 2026,
      requested_year: 2026,
      is_fallback: false,
      is_stale: false,
      overridden: false,
      source: 'fixture',
      source_url: '',
      verified_on: '',
    },
    state_rates: null,
    prior_year_agi: null,
    safe_harbor_multiplier: null,
    federal_required_annual_payment: noPriorYear(),
    state_required_annual_payment: noPriorYear(),
    state_safe_harbor: null,
  } as unknown as TaxEstimateResponse;
}

function noPriorYear() {
  return {
    amount: 0,
    basis: 'current_year',
    current_year: 0,
    prior_year: null,
    current_share: 0.9,
    prior_share: null,
    prior_year_excluded: false,
  } as const;
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('taxes recalculation debounce', () => {
  it('does not recalculate after the page has unmounted', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(estimate());
    vi.mocked(recalculateTaxEstimate).mockResolvedValue(estimate());
    const view = render(Page);
    const input = await screen.findByLabelText('W-2 income YTD');
    vi.useFakeTimers();
    await fireEvent.input(input, { target: { value: '1000' } });
    view.unmount();
    await vi.advanceTimersByTimeAsync(1000);
    expect(recalculateTaxEstimate).not.toHaveBeenCalled();
  });

  it('offers no method and sends none', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(estimate());
    vi.mocked(recalculateTaxEstimate).mockResolvedValue(estimate());
    render(Page);
    const input = await screen.findByLabelText('W-2 income YTD');
    expect(screen.queryByText('Method')).toBeNull();
    vi.useFakeTimers();
    await fireEvent.input(input, { target: { value: '1000' } });
    await vi.advanceTimersByTimeAsync(1000);
    expect(recalculateTaxEstimate).toHaveBeenCalledTimes(1);
    expect(vi.mocked(recalculateTaxEstimate).mock.calls[0][0]).not.toHaveProperty('method');
  });
});

describe('due for the year', () => {
  it('shows what is still required and the projected balance at filing', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      federal_required_remaining: 10_000,
      federal_net_due: 12_000,
    });
    render(Page);
    const required = await screen.findByText('Still required this year');
    expect(required.closest('.record-row')?.textContent).toContain('$10,000.00');
    const balance = screen.getByText('Projected balance at filing');
    expect(balance.closest('.record-row')?.textContent).toContain('$12,000.00');
    expect(screen.queryByText('Net due')).toBeNull();
  });
});

describe('SE income period', () => {
  it('shows the current month beside the projection when income is posted', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      annualization_months: 9,
      se_income_through: '2026-09-30',
      se_income_in_progress: { through: '2026-10-30', amount: 450 },
    });
    render(Page);
    expect(await screen.findByText('not yet in the projection')).toBeTruthy();
    expect(screen.getByText(/October/)).toBeTruthy();
    expect(screen.getByText('$450.00')).toBeTruthy();
  });

  it('has no current month line when there is nothing to show', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(estimate());
    render(Page);
    await screen.findByText('How income is annualized');
    expect(screen.queryByText('not yet in the projection')).toBeNull();
  });

  it.each([
    [9, '2026-09-30', 'Sep 30', true],
    [12, '2026-12-31', 'Dec 31', false],
  ])('labels the net income cutoff for %i months', async (months, through, label, capped) => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      quarter: 4,
      annualization_months: months,
      annualization_period_months: 12,
      se_income_through: through,
    });
    render(Page);
    expect(
      await screen.findByText(
        (_, element) =>
          element?.classList.contains('breakdown-label') === true &&
          element.textContent?.replace(/\s+/g, ' ').trim() === `SE income (net, through ${label})`,
      ),
    ).toBeTruthy();
    expect(screen.queryByText('SE income (YTD)')).toBeNull();
    await fireEvent.click(screen.getByText('How income is annualized'));
    expect(screen.getByText(/For Q4, the IRS period is the first 12 months/)).toBeTruthy();
    expect(screen.getAllByText(new RegExp(`12/${months}`)).length).toBeGreaterThan(0);
    expect(!!screen.queryByText(/This projection uses a shorter span/)).toBe(capped);
  });
});

describe('SE tax explainer', () => {
  async function explainer(overrides: Partial<TaxEstimateResponse>): Promise<string> {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      ss_wage_base: 184_500,
      ...overrides,
    });
    render(Page);
    await fireEvent.click(await screen.findByText('How SE tax works'));
    return (screen.getByText(/SE tax is 15\.3%/).textContent ?? '').replace(/\s+/g, ' ');
  }

  it("says a single filer's wages used up the wage base", async () => {
    const text = await explainer({
      filing_status: 'single',
      se_income_annualized: 100_000,
      w2_income_annualized: 184_500,
      se_ss_wages: 184_500,
      se_tax: 2678.15,
    });
    expect(text).toMatch(/Your W-2 wages \(\$184,500\.00\).*leaving \$0\.00 for SE income/);
    expect(text).toContain('SE income pays only the 2.9% Medicare rate.');
    expect(text).not.toContain("spouse's");
  });

  it("says a joint return's wages are taken to be the spouse's", async () => {
    const text = await explainer({
      filing_status: 'mfj',
      se_income_annualized: 100_000,
      w2_income_annualized: 120_000,
      se_ss_wages: 0,
      se_tax: 14129.55,
    });
    expect(text).toContain("taken to be your spouse's");
    expect(text).not.toContain('Your W-2 wages');
  });

  it('says nothing about the wage base under the $400 floor', async () => {
    const text = await explainer({
      filing_status: 'single',
      se_income_annualized: 300,
      w2_income_annualized: 200_000,
      se_ss_wages: 200_000,
      se_tax: 0,
    });
    expect(text).toContain('Under $400 of net earnings there is no SE tax.');
    expect(text).not.toContain('Your W-2 wages');
    expect(text).not.toContain('Medicare rate');
  });
});

describe('safe harbor', () => {
  function safeHarbor(overrides: Partial<TaxEstimateResponse>): TaxEstimateResponse {
    return {
      ...estimate(),
      prior_year_agi: null,
      safe_harbor_multiplier: 1.1,
      ...overrides,
    };
  }

  it('says when the prior-year AGI is missing and 110% was assumed', async () => {
    // #1073's first scenario: 90% of a 20,000 tax against 110% of 40,000.
    vi.mocked(getTaxEstimate).mockResolvedValue(
      safeHarbor({
        federal_required_annual_payment: {
          amount: 18_000,
          basis: 'current_year',
          current_year: 18_000,
          prior_year: 44_000,
          current_share: 0.9,
          prior_share: 1.1,
          prior_year_excluded: false,
        },
      }),
    );
    render(Page);
    expect(await screen.findByText(/adjusted gross income is not entered/)).toBeTruthy();
    expect(screen.getByText("Last year's tax")).toBeTruthy();
    expect(screen.getByText('110%')).toBeTruthy();
    await fireEvent.click(screen.getByText('How the required annual payment is chosen'));
    expect(screen.getByText(/110% is assumed/)).toBeTruthy();
    expect(
      screen.getByText(
        /Federal: 90% of this year's tax \(\$18,000\.00\) applies, since it is not more than 110% of last year's \(\$44,000\.00\)/,
      ),
    ).toBeTruthy();
    await fireEvent.click(screen.getByText('How the quarterly amount is determined'));
    expect(screen.getByText(/holds only while the projection does/)).toBeTruthy();
  });

  it('names the prior-year side when it is smaller, and the reason for 100%', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(
      safeHarbor({
        prior_year_agi: 120_000,
        safe_harbor_multiplier: 1,
        federal_required_annual_payment: {
          amount: 15_000,
          basis: 'prior_year',
          current_year: 18_000,
          prior_year: 15_000,
          current_share: 0.9,
          prior_share: 1,
          prior_year_excluded: false,
        },
      }),
    );
    render(Page);
    await fireEvent.click(await screen.findByText('How the required annual payment is chosen'));
    expect(
      screen.getByText(
        /Federal: 100% of last year's tax \(\$15,000\.00\) applies, since it is less/,
      ),
    ).toBeTruthy();
    expect(screen.getByText(/AGI was \$150,000 or less/)).toBeTruthy();
    expect(screen.queryByText(/adjusted gross income is not entered/)).toBeNull();
    await fireEvent.click(screen.getByText('How the quarterly amount is determined'));
    expect(screen.getByText(/however this year's income turns out/)).toBeTruthy();
  });

  it('shows the notice whenever a multiplier was applied without the AGI', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      prior_year_agi: null,
      safe_harbor_multiplier: 1.1,
    });
    render(Page);
    expect(await screen.findByText(/adjusted gross income is not entered/)).toBeTruthy();
  });

  it('shows no notice and no prior-year row with no prior-year tax entered', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(estimate());
    render(Page);
    await screen.findByText('How income is annualized');
    expect(screen.queryByText(/adjusted gross income is not entered/)).toBeNull();
    expect(screen.queryByText(/of last year's tax$/)).toBeNull();
    expect(screen.queryByText("Last year's tax")).toBeNull();
    await fireEvent.click(screen.getByText('How the required annual payment is chosen'));
    expect(screen.getByText(/no prior-year tax is entered, so it is 90%/)).toBeTruthy();
    await fireEvent.click(screen.getByText('How the quarterly amount is determined'));
    const quarterly = screen.getByText(/the installment is the regular one/).textContent ?? '';
    expect(quarterly).not.toMatch(/safe harbor|method/i);
  });
});

describe('filing status and the state safe-harbor rule', () => {
  const PROVENANCE = {
    year: 2026,
    requested_year: 2026,
    is_fallback: false,
    is_stale: false,
    overridden: false,
    source: 'fixture',
    source_url: '',
    verified_on: '2026-12-05',
  };

  function payment(overrides: Record<string, unknown>) {
    return {
      ...noPriorYear(),
      ...overrides,
    } as TaxEstimateResponse['state_required_annual_payment'];
  }

  function bundledRule(overrides: Record<string, unknown> = {}) {
    return {
      bundled: true,
      provenance: { ...PROVENANCE, source: 'Colorado DR 0204', year: 2025, is_fallback: true },
      current_year_share: 0.7,
      has_prior_year_option: true,
      prior_year_share: 1,
      higher_share: 1.1,
      higher_when_agi_over: 150_000,
      agi_basis: 'federal',
      agi_source: null,
      agi_used: null,
      agi_assumed: false,
      excluded_when_current_agi_at_least: null,
      omitted_reason: '',
      ...overrides,
    } as TaxEstimateResponse['state_safe_harbor'];
  }

  function withState(overrides: Partial<TaxEstimateResponse>): TaxEstimateResponse {
    return {
      ...estimate(),
      state: 'CO',
      state_name: 'Colorado',
      state_available: true,
      state_unavailable_reason: '',
      state_starts_from: 'federal_taxable_income',
      state_installment_schedule: [0.25, 0.5, 0.75, 1],
      state_tax: 4_000,
      state_rates: PROVENANCE,
      state_required_annual_payment: payment({
        amount: 2_800,
        current_year: 2_800,
        current_share: 0.7,
      }),
      state_safe_harbor: bundledRule(),
      ...overrides,
    };
  }

  async function disclosure(summary: string): Promise<string> {
    await fireEvent.click(await screen.findByText(summary));
    const details = screen.getByText(summary).closest('details');
    return (details?.textContent ?? '').replace(/\s+/g, ' ');
  }

  it('shows the filing status by its label', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      filing_status: 'hoh',
      filing_status_label: 'Head of household',
    });
    render(Page);
    expect(await screen.findByText('Head of household')).toBeTruthy();
    expect(screen.queryByText('HOH')).toBeNull();
    expect(await disclosure('How tax liability is computed')).toContain(
      '2026 brackets for head of household',
    );
  });

  it('gives a 70% state its own share and applicable percentages', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(withState({}));
    render(Page);
    expect(await screen.findByText("This year's tax")).toBeTruthy();
    expect(screen.getAllByText('70%').length).toBeGreaterThan(0);
    expect(screen.getAllByText('90%').length).toBeGreaterThan(0);
    const quarterly = await disclosure('How the quarterly amount is determined');
    expect(quarterly).toContain('22.5%, 45%, 67.5% or 90%');
    expect(quarterly).toContain('17.5%, 35%, 52.5% or 70%');
    const rule = await disclosure('How the required annual payment is chosen');
    expect(rule).toContain(
      "Colorado: no prior-year tax is entered, so it is 70% of this year's tax.",
    );
    expect(rule).toContain(
      "Colorado's own rule is 70% of this year's tax or 100% of last year's, 110% when last year's federal AGI was over $150,000.",
    );
    expect(rule).not.toContain('applies the federal rule');
    // The rule's provenance renders through the rates' own line, fallback and all.
    expect(screen.getByText('Colorado DR 0204')).toBeTruthy();
    expect(screen.getByText(/No 2026 figures are bundled\. Showing 2025/)).toBeTruthy();
  });

  it('reads "Not available" where the high-income exclusion removed the prior-year side', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(
      withState({
        state: 'CA',
        state_name: 'California',
        state_starts_from: 'federal_agi',
        state_agi: 1_200_000,
        state_required_annual_payment: payment({
          amount: 90_000,
          current_year: 90_000,
          prior_year_excluded: true,
        }),
        state_safe_harbor: bundledRule({
          current_year_share: 0.9,
          agi_basis: 'state',
          excluded_when_current_agi_at_least: 1_000_000,
        }),
      }),
    );
    render(Page);
    expect(await screen.findByText('Not available')).toBeTruthy();
    expect(screen.getByText("Last year's tax")).toBeTruthy();
    const rule = await disclosure('How the required annual payment is chosen');
    expect(rule).toContain(
      "California: last year's tax cannot be used, so it is 90% of this year's tax.",
    );
    expect(rule).toContain(
      "110% when last year's California AGI was over $150,000. Last year's tax cannot be used once this year's California AGI is $1,000,000 or more",
    );
    expect(rule).toContain("projected at $1,200,000.00, so last year's tax cannot be used.");
  });

  it('says a state with no prior-year option has none', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(
      withState({
        state_safe_harbor: bundledRule({
          has_prior_year_option: false,
          prior_year_share: null,
          higher_share: null,
          higher_when_agi_over: null,
          agi_basis: null,
        }),
      }),
    );
    render(Page);
    const rule = await disclosure('How the required annual payment is chosen');
    expect(rule).toContain(
      "Colorado's own rule is 70% of this year's tax. Colorado has no prior-year option.",
    );
  });

  it('says the federal rule stands in when the state has none bundled', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(
      withState({
        state: 'NY',
        state_name: 'New York',
        state_required_annual_payment: payment({ amount: 3_600, current_year: 3_600 }),
        state_safe_harbor: bundledRule({
          bundled: false,
          provenance: null,
          current_year_share: 0.9,
          omitted_reason: 'Its own form could not be confirmed.',
        }),
      }),
    );
    render(Page);
    const rule = await disclosure('How the required annual payment is chosen');
    expect(rule).toContain(
      "New York's own rule is not bundled, so the federal rule is applied to its tax. Its own form could not be confirmed.",
    );
    expect(rule).not.toContain("New York's own rule is 90%");
    expect(screen.queryByText('New York safe-harbor rule')).toBeNull();
  });

  it('says federal AGI stood in for the state AGI, and when neither was entered', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(
      withState({
        state: 'CA',
        state_name: 'California',
        state_required_annual_payment: payment({
          amount: 3_600,
          current_year: 3_600,
          prior_year: 5_500,
          current_share: 0.9,
          prior_share: 1.1,
        }),
        state_safe_harbor: bundledRule({
          current_year_share: 0.9,
          agi_basis: 'state',
          agi_source: 'federal',
          agi_used: 200_000,
        }),
      }),
    );
    render(Page);
    expect(await disclosure('How the required annual payment is chosen')).toContain(
      "Last year's California AGI is not entered, so federal AGI is used for it.",
    );
    cleanup();

    vi.mocked(getTaxEstimate).mockResolvedValue(
      withState({ state_safe_harbor: bundledRule({ agi_assumed: true }) }),
    );
    render(Page);
    expect(
      await screen.findByText(
        /Colorado's required annual payment counts 110% of last year's state tax/,
      ),
    ).toBeTruthy();
  });

  it('quotes the married-filing-separately threshold', async () => {
    const mfs = {
      ...estimate(),
      filing_status: 'mfs',
      filing_status_label: 'Married filing separately',
      safe_harbor_agi_threshold: 75_000,
      safe_harbor_multiplier: 1.1,
    } as TaxEstimateResponse;
    vi.mocked(getTaxEstimate).mockResolvedValue(mfs);
    render(Page);
    expect(await screen.findByText(/If it was \$75,000 or less, 100% is enough/)).toBeTruthy();
    cleanup();

    vi.mocked(getTaxEstimate).mockResolvedValue({ ...mfs, prior_year_agi: 80_000 });
    render(Page);
    expect(await disclosure('How the required annual payment is chosen')).toContain(
      "It is 110% because last year's AGI was over $75,000.",
    );
  });

  it('names the separate-return and head-of-household rules it does not check', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(estimate());
    render(Page);
    expect(await screen.findByText(/Whether you qualify as head of household/)).toBeTruthy();
  });
});
