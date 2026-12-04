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
    method: 'annualized',
    filing_status: 'single',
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
  } as unknown as TaxEstimateResponse;
}

function noPriorYear() {
  return { amount: 0, basis: 'current_year', current_year: 0, prior_year: null } as const;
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
      method: 'safe_harbor',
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
        },
      }),
    );
    render(Page);
    expect(await screen.findByText(/adjusted gross income is not entered/)).toBeTruthy();
    expect(screen.getByText("110% of last year's tax")).toBeTruthy();
    await fireEvent.click(screen.getByText('How the required annual payment is chosen'));
    expect(screen.getByText(/110% is assumed/)).toBeTruthy();
    expect(
      screen.getByText(
        /Federal: 90% of this year's tax \(\$18,000\.00\) applies, since it is not more than 110% of last year's \(\$44,000\.00\)/,
      ),
    ).toBeTruthy();
    await fireEvent.click(screen.getByText('How the quarterly amount is determined'));
    expect(screen.getByText(/only while the projection holds/)).toBeTruthy();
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

  it('shows the notice on the annualized method too, which takes the same payment', async () => {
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
    await fireEvent.click(screen.getByText('How the required annual payment is chosen'));
    expect(screen.getByText(/no prior-year tax is entered, so it is 90%/)).toBeTruthy();
    await fireEvent.click(screen.getByText('How the quarterly amount is determined'));
    expect(screen.getByText(/asks the same quarterly amount as safe harbor/)).toBeTruthy();
  });
});
