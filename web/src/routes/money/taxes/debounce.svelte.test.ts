import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { EarnerFigures, TaxEstimateResponse, TaxInputs } from '$lib/money/api';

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
    se_income_ledger: 'studio',
    se_income_available: true,
    se_income_unavailable_reason: null,
    se_accounts_uncounted: [],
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
    earners: { you: figures(), spouse: null },
    inputs: inputs(),
  } as unknown as TaxEstimateResponse;
}

function figures(overrides: Partial<EarnerFigures> = {}): EarnerFigures {
  return {
    se_income_ytd: 0,
    se_income_annualized: 0,
    se_net_earnings: 0,
    se_tax: 0,
    half_se_deduction: 0,
    wages_annualized: 0,
    ss_wages_annualized: 0,
    ss_wage_base_left: 0,
    medicare_wages: 0,
    federal_withholding: 0,
    state_withholding: 0,
    w2_months: 12,
    ...overrides,
  };
}

function inputs(
  overrides: {
    you?: Partial<TaxInputs['you']>;
    spouse?: Partial<TaxInputs['spouse']>;
    federal_estimated_paid?: number;
    state_estimated_paid?: number;
  } = {},
): TaxInputs {
  const earner = {
    wages: 0,
    ss_wages: null,
    federal_withholding: 0,
    state_withholding: 0,
    w2_months: 12,
  };
  return {
    federal_estimated_paid: overrides.federal_estimated_paid ?? 0,
    state_estimated_paid: overrides.state_estimated_paid ?? 0,
    you: { ...earner, ...overrides.you },
    spouse: { ...earner, se_income_ytd: 0, ...overrides.spouse },
  };
}

function group(name: string) {
  return within(screen.getByRole('group', { name }));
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
  vi.clearAllMocks();
});

describe('taxes recalculation debounce', () => {
  it('does not recalculate after the page has unmounted', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(estimate());
    vi.mocked(recalculateTaxEstimate).mockResolvedValue(estimate());
    const view = render(Page);
    await screen.findByRole('group', { name: 'Your income' });
    const input = group('Your income').getByLabelText('W-2 wages YTD (box 1)');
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
    await screen.findByRole('group', { name: 'Your income' });
    const input = group('Your income').getByLabelText('W-2 wages YTD (box 1)');
    expect(screen.queryByText('Method')).toBeNull();
    vi.useFakeTimers();
    await fireEvent.input(input, { target: { value: '1000' } });
    await vi.advanceTimersByTimeAsync(1000);
    expect(recalculateTaxEstimate).toHaveBeenCalledTimes(1);
    expect(vi.mocked(recalculateTaxEstimate).mock.calls[0][0]).not.toHaveProperty('method');
  });
});

describe("your income and your spouse's", () => {
  const STORED = inputs({
    you: { wages: 30_000, ss_wages: 25_000, federal_withholding: 4_000, state_withholding: 900 },
    spouse: { wages: 20_000, federal_withholding: 2_500, w2_months: 6, se_income_ytd: 5_000 },
    federal_estimated_paid: 1_000,
    state_estimated_paid: 300,
  });

  const JOINT = { filing_status: 'mfj', filing_status_label: 'Married filing jointly' } as const;

  function valueOf(groupName: string, label: string): string {
    return (group(groupName).getByLabelText(label) as HTMLInputElement).value;
  }

  it('fills the fields from the stored inputs, not the annualized figures', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      ...JOINT,
      federal_withholding: 99_999,
      inputs: STORED,
    });
    render(Page);
    await screen.findByRole('group', { name: 'Your income' });
    expect(valueOf('Your income', 'W-2 wages YTD (box 1)')).toBe('30000');
    expect(valueOf('Your income', 'Social Security wages YTD (box 3)')).toBe('25000');
    expect(valueOf('Your income', 'Federal withholding YTD')).toBe('4000');
    expect(valueOf('Your income', 'State withholding YTD')).toBe('900');
    expect(valueOf('Your income', 'W-2 employment months')).toBe('12');
    expect(valueOf("Spouse's income", 'W-2 wages YTD (box 1)')).toBe('20000');
    expect(valueOf("Spouse's income", 'Federal withholding YTD')).toBe('2500');
    expect(valueOf("Spouse's income", 'W-2 employment months')).toBe('6');
    expect(valueOf("Spouse's income", 'Self-employment net income YTD')).toBe('5000');
    expect((screen.getByLabelText('Federal estimated paid') as HTMLInputElement).value).toBe(
      '1000',
    );
    expect((screen.getByLabelText('State estimated paid') as HTMLInputElement).value).toBe('300');
  });

  it('leaves box 3 blank when it is the same as wages', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      inputs: inputs({ you: { wages: 30_000 } }),
    });
    render(Page);
    await screen.findByRole('group', { name: 'Your income' });
    const box3 = group('Your income').getByLabelText(
      'Social Security wages YTD (box 3)',
    ) as HTMLInputElement;
    expect(box3.value).toBe('');
    expect(box3.placeholder).toBe('Same as wages');
  });

  it('has no spouse group off a joint return, and says saved figures are not counted', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({ ...estimate(), inputs: STORED });
    render(Page);
    await screen.findByRole('group', { name: 'Your income' });
    expect(screen.queryByRole('group', { name: "Spouse's income" })).toBeNull();
    expect(screen.queryByLabelText('Self-employment net income YTD')).toBeNull();
    expect(
      screen.getByText("Your spouse's figures are saved but not counted on this return."),
    ).toBeTruthy();
  });

  it('says nothing about spouse figures that are all at their defaults', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(estimate());
    render(Page);
    await screen.findByRole('group', { name: 'Your income' });
    expect(screen.queryByText(/saved but not counted/)).toBeNull();
  });

  it('shows the spouse group on a joint return, with no caption', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({ ...estimate(), ...JOINT, inputs: STORED });
    render(Page);
    expect(await screen.findByRole('group', { name: "Spouse's income" })).toBeTruthy();
    const headings = screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent?.trim());
    expect(headings).toEqual(['Your income', "Spouse's income", 'Payments']);
    expect(screen.queryByText(/saved but not counted/)).toBeNull();
  });

  it("posts only the spouse when the spouse's figure is edited", async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({ ...estimate(), ...JOINT, inputs: STORED });
    vi.mocked(recalculateTaxEstimate).mockResolvedValue(estimate());
    render(Page);
    await screen.findByRole('group', { name: "Spouse's income" });
    vi.useFakeTimers();
    await fireEvent.input(group("Spouse's income").getByLabelText('W-2 wages YTD (box 1)'), {
      target: { value: '21000' },
    });
    await vi.advanceTimersByTimeAsync(1000);
    expect(recalculateTaxEstimate).toHaveBeenCalledTimes(1);
    const body = vi.mocked(recalculateTaxEstimate).mock.calls[0][0];
    expect(Object.keys(body)).toEqual(['spouse']);
    expect(body.spouse).toMatchObject({ wages: 21_000, se_income_ytd: 5_000, w2_months: 6 });
  });

  it('sends a group again with the next edit when its post failed', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({ ...estimate(), inputs: STORED });
    vi.mocked(recalculateTaxEstimate)
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValue(estimate());
    render(Page);
    await screen.findByRole('group', { name: 'Your income' });
    vi.useFakeTimers();
    await fireEvent.input(group('Your income').getByLabelText('W-2 wages YTD (box 1)'), {
      target: { value: '31000' },
    });
    await vi.advanceTimersByTimeAsync(1000);
    await fireEvent.input(screen.getByLabelText('Federal estimated paid'), {
      target: { value: '2000' },
    });
    await vi.advanceTimersByTimeAsync(1000);
    expect(recalculateTaxEstimate).toHaveBeenCalledTimes(2);
    const body = vi.mocked(recalculateTaxEstimate).mock.calls[1][0];
    expect(Object.keys(body).sort()).toEqual([
      'federal_estimated_paid',
      'state_estimated_paid',
      'you',
    ]);
    expect(body.you).toMatchObject({ wages: 31_000 });
  });

  it('posts a cleared box 3 as the same as wages, and payments on their own', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({ ...estimate(), inputs: STORED });
    vi.mocked(recalculateTaxEstimate).mockResolvedValue(estimate());
    render(Page);
    await screen.findByRole('group', { name: 'Your income' });
    vi.useFakeTimers();
    await fireEvent.input(
      group('Your income').getByLabelText('Social Security wages YTD (box 3)'),
      { target: { value: '' } },
    );
    await vi.advanceTimersByTimeAsync(1000);
    let body = vi.mocked(recalculateTaxEstimate).mock.calls[0][0];
    expect(Object.keys(body)).toEqual(['you']);
    expect(body.you).toMatchObject({ wages: 30_000, ss_wages: null });
    expect(body.you).not.toHaveProperty('se_income_ytd');

    await fireEvent.input(screen.getByLabelText('Federal estimated paid'), {
      target: { value: '2000' },
    });
    await vi.advanceTimersByTimeAsync(1000);
    body = vi.mocked(recalculateTaxEstimate).mock.calls[1][0];
    expect(body).toEqual({ federal_estimated_paid: 2_000, state_estimated_paid: 300 });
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

describe('the tax ledger', () => {
  it('names the ledger SE income comes from, and asks for no other', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(estimate());
    render(Page);
    expect(await screen.findByText('from studio')).toBeTruthy();
    expect(vi.mocked(getTaxEstimate).mock.calls[0]).toEqual([]);
  });

  it('says SE income is not counted when no ledger is used for taxes', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      se_income_ledger: null,
      se_income_available: false,
      se_income_unavailable_reason: 'no_tax_ledger',
    });
    render(Page);
    expect(await screen.findByText(/No ledger is used for tax calculations/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Choose one under Ledgers' })).toBeTruthy();
    expect(screen.queryByText('from studio')).toBeNull();
  });

  it('notes the accounts with postings that no pattern counts', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      se_accounts_uncounted: [{ account: 'Income:Speaking', amount: 300 }],
    });
    render(Page);
    expect(await screen.findByText(/One account in studio/)).toBeTruthy();
    expect(screen.getByText(/Income:Speaking/)).toBeTruthy();
    expect(screen.queryByText(/^Show the other/)).toBeNull();
  });

  it('names a few income accounts and puts the rest behind a disclosure', async () => {
    const expenses = Array.from({ length: 52 }, (_, i) => ({
      account: `Expenses:Category${i}`,
      amount: 9000 + i,
    }));
    const income = ['Gifts', 'Interest', 'Refunds', 'Speaking', 'Tutoring'].map((name, i) => ({
      account: `Income:${name}`,
      amount: 100 * (i + 1),
    }));
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      se_accounts_uncounted: [...expenses, ...income],
    });
    render(Page);
    const count = await screen.findByText(/57 accounts in studio/);
    const notice = count.closest('.page-notice') as HTMLElement;
    const details = within(notice)
      .getByText('Show the other 54')
      .closest('details') as HTMLDetailsElement;
    expect(details.open).toBe(false);

    const shown = [...notice.querySelectorAll('p')].map((p) => p.textContent).join(' ');
    expect(shown).toMatch(/Income:Tutoring, Income:Speaking, Income:Refunds, and 2 more\./);
    expect(shown).not.toContain('Expenses:');

    const hidden = [...details.querySelectorAll('li')].map((li) => li.textContent);
    expect(hidden).toHaveLength(54);
    expect(hidden.slice(0, 3)).toEqual(['Income:Interest', 'Income:Gifts', 'Expenses:Category0']);
    expect(
      within(notice)
        .getByRole('link', { name: 'Review the counted accounts' })
        .getAttribute('href'),
    ).toBe('/istota/money/settings/taxes');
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
          element.textContent?.replace(/\s+/g, ' ').trim() ===
            `SE income (net, through ${label}) from studio`,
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

  it("takes the taxable base per spouse, so a spouse's loss does not lower it", async () => {
    const text = await explainer({
      filing_status: 'mfj',
      se_income_annualized: 0,
      se_tax: 11_304.39,
      earners: {
        you: figures({
          se_income_ytd: 20_000,
          se_income_annualized: 80_000,
          se_net_earnings: 73_880,
          se_tax: 11_304.39,
          ss_wage_base_left: 184_500,
        }),
        spouse: figures({ se_income_ytd: -20_000, se_income_annualized: -80_000 }),
      },
    });
    expect(text).toContain('The taxable base is $73,880.00.');
  });

  it('says your own box 3 wages used up your wage base', async () => {
    const text = await explainer({
      filing_status: 'single',
      se_income_annualized: 100_000,
      w2_income_annualized: 184_500,
      se_tax: 2678.15,
      earners: {
        you: figures({
          se_income_annualized: 100_000,
          se_net_earnings: 92_350,
          se_tax: 2678.15,
          wages_annualized: 184_500,
          ss_wages_annualized: 184_500,
          ss_wage_base_left: 0,
        }),
        spouse: null,
      },
    });
    expect(text).toMatch(
      /Your Social Security wages \(W-2 box 3, \$184,500\.00\) count against the 2026 Social Security wage base \(\$184,500\.00\) first, leaving \$0\.00 for your SE income\./,
    );
    expect(text).toContain('Your SE income pays only the 2.9% Medicare rate.');
    expect(text).not.toContain('spouse');
  });

  it("says your spouse's wages leave your wage base whole", async () => {
    const text = await explainer({
      filing_status: 'mfj',
      se_income_annualized: 100_000,
      w2_income_annualized: 120_000,
      se_tax: 14129.55,
      earners: {
        you: figures({
          se_income_annualized: 100_000,
          se_net_earnings: 92_350,
          se_tax: 14129.55,
          ss_wage_base_left: 184_500,
        }),
        spouse: figures({
          wages_annualized: 120_000,
          ss_wages_annualized: 120_000,
          ss_wage_base_left: 64_500,
        }),
      },
    });
    expect(text).toContain(
      "Your spouse's Social Security wages count against their own wage base, not yours.",
    );
    expect(text).not.toContain('taken to be');
    expect(text).not.toContain('Your Social Security wages');
  });

  it('gives each spouse with SE tax a row and a sentence of their own', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      filing_status: 'mfj',
      filing_status_label: 'Married filing jointly',
      ss_wage_base: 184_500,
      se_income_ytd: 30_000,
      se_income_annualized: 120_000,
      se_tax: 16_955.82,
      earners: {
        you: figures({
          se_income_ytd: 25_000,
          se_income_annualized: 100_000,
          se_net_earnings: 92_350,
          se_tax: 14_129.55,
          ss_wages_annualized: 150_000,
          ss_wage_base_left: 34_500,
        }),
        spouse: figures({
          se_income_ytd: 5_000,
          se_income_annualized: 20_000,
          se_net_earnings: 18_470,
          se_tax: 2_826.27,
          ss_wage_base_left: 184_500,
        }),
      },
      inputs: inputs({ spouse: { se_income_ytd: 5_000 } }),
    });
    render(Page);
    const yours = await screen.findByText('Your SE tax');
    expect(yours.closest('.record-row')?.textContent).toContain('$14,129.55');
    const theirs = screen.getByText("Spouse's SE tax");
    expect(theirs.closest('.record-row')?.textContent).toContain('$2,826.27');
    const total = screen.getByText('SE tax');
    expect(total.closest('.record-row')?.textContent).toContain('$16,955.82');
    const spouseIncome = screen.getByText(/Spouse's SE income/);
    expect(spouseIncome.closest('.record-row')?.textContent).toContain('$5,000.00');
    const ledger = screen.getByText(/^SE income \(net, through/);
    expect(ledger.closest('.record-row')?.textContent).toContain('$25,000.00');

    await fireEvent.click(screen.getByText('How SE tax works'));
    const text = (screen.getByText(/SE tax is 15\.3%/).textContent ?? '').replace(/\s+/g, ' ');
    expect(text).toContain('leaving $34,500.00 for your SE income');
    expect(text).toContain('Your SE income above that pays only the 2.9% Medicare rate.');
    expect(text).toContain('Each spouse has their own wage base');
  });

  it('has one SE tax row when only one spouse owes it', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      filing_status: 'mfj',
      se_tax: 1_000,
      earners: { you: figures({ se_tax: 1_000 }), spouse: figures() },
    });
    render(Page);
    await screen.findByText('SE tax');
    expect(screen.queryByText('Your SE tax')).toBeNull();
    expect(screen.queryByText("Spouse's SE tax")).toBeNull();
    expect(screen.queryByText(/Spouse's SE income/)).toBeNull();
  });

  it('says nothing about the wage base under the $400 floor', async () => {
    const text = await explainer({
      filing_status: 'single',
      se_income_annualized: 300,
      w2_income_annualized: 200_000,
      se_tax: 0,
      earners: {
        you: figures({
          se_income_annualized: 300,
          se_net_earnings: 0,
          wages_annualized: 200_000,
          ss_wages_annualized: 200_000,
        }),
        spouse: null,
      },
    });
    expect(text).toContain('Under $400 of net earnings there is no SE tax.');
    expect(text).not.toContain('Social Security wages');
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

describe('an annualized business loss', () => {
  function alertText(): string {
    const alert = screen.getByText(/annualized like a profit/).closest('[role], .page-notice');
    return (alert?.textContent ?? '').replace(/\s+/g, ' ');
  }

  it('names whose loss and what it counts as, for you and your spouse', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      filing_status: 'mfj',
      earners: {
        you: figures({ se_income_ytd: -6_000, se_income_annualized: -24_000 }),
        spouse: figures({ se_income_ytd: -1_500, se_income_annualized: -6_000 }),
      },
    });
    render(Page);
    await screen.findAllByText(/annualized like a profit/);
    const text = alertText();
    expect(text).toContain('Your business loss so far is annualized like a profit');
    expect(text).toContain('counts as a $24,000.00 loss for the year');
    expect(text).toContain("Your spouse's business loss so far");
    expect(text).toContain('counts as a $6,000.00 loss for the year');
    expect(text).toContain('An installment figured from this year');
  });

  it('says the installment stays put when it is figured from last year', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      federal_required_annual_payment: { ...noPriorYear(), basis: 'prior_year' },
      earners: {
        you: figures({ se_income_ytd: -6_000, se_income_annualized: -24_000 }),
        spouse: null,
      },
    });
    render(Page);
    await screen.findAllByText(/annualized like a profit/);
    const text = alertText();
    expect(text).toContain("figured from last year's tax and do not change");
    expect(text).not.toContain('can then be too low');
  });

  it('is not shown once the whole year is counted', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue({
      ...estimate(),
      quarter: 4,
      annualization_months: 12,
      annualization_period_months: 12,
      se_income_through: '2026-12-31',
      earners: {
        you: figures({ se_income_ytd: -6_000, se_income_annualized: -6_000 }),
        spouse: null,
      },
    });
    render(Page);
    await screen.findByText(/How income is annualized/);
    expect(screen.queryByText(/annualized like a profit/)).toBeNull();
  });
});

describe('the disclaimer', () => {
  it('comes before where the rates come from', async () => {
    vi.mocked(getTaxEstimate).mockResolvedValue(estimate());
    render(Page);
    const rates = await screen.findByText('Where these rates come from');
    const disclaimer = screen.getByText(/Only US self-employment tax estimates/);
    expect(
      disclaimer.compareDocumentPosition(rates) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});

/* jsdom does no layout, so what keeps the cards inside a 320px screen is held
   by the rules themselves. */
describe('the tax page on a narrow phone', () => {
  const source = readFileSync(join(process.cwd(), 'src/routes/money/taxes/+page.svelte'), 'utf8');

  it('lets no child widen the column', () => {
    const phone = source.match(/@media \(max-width: 640px\) \{([\s\S]*?)\n {2}\}/)?.[1] ?? '';
    expect(phone).toMatch(/\.tax-layout \{\s*grid-template-columns: minmax\(0, 1fr\);/);
    expect(source).toContain('grid-template-columns: 280px minmax(0, 1fr);');
  });

  it('puts a breakdown label above its figures where both do not fit', () => {
    expect(source).toMatch(/\.breakdown-table \{[^}]*container-type: inline-size;/);
    const narrow = source.match(/@container \(max-width: 18rem\) \{([\s\S]*?)\n {2}\}/)?.[1] ?? '';
    expect(narrow).toMatch(/\.record-row \{\s*flex-wrap: wrap;/);
    expect(narrow).toMatch(/\.record-row \.breakdown-label \{\s*flex-basis: 100%;/);
  });
});
