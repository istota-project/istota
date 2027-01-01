import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';

const charts = vi.hoisted(() => [] as { data: any; options: any }[]);
vi.mock('chart.js', () => {
  class Chart {
    static register() {}
    constructor(_canvas: unknown, config: { data: any; options: any }) {
      charts.push(config);
    }
    destroy() {}
  }
  const part = {};
  return {
    Chart,
    BarController: part,
    BarElement: part,
    LineController: part,
    LineElement: part,
    PointElement: part,
    CategoryScale: part,
    LinearScale: part,
    Tooltip: part,
    Legend: part,
  };
});
vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('$lib/money/api', async (original) => ({
  ...(await original<typeof import('$lib/money/api')>()),
  getCashFlow: vi.fn(),
}));

import { getCashFlow, type CashFlowRow } from '$lib/money/api';
import { selectedLedger } from '$lib/money/stores/ledger';
import { selectedReportYear } from '$lib/money/stores/transactions';
import CashFlowPage from './cash-flow/+page.svelte';

function answer(rows: CashFlowRow[], operating_currency?: string) {
  vi.mocked(getCashFlow).mockResolvedValue({
    status: 'ok',
    report_type: 'cash-flow',
    year: 2026,
    row_count: rows.length,
    results: rows,
    operating_currency,
  });
}

const row = (
  month: number,
  account: string,
  position: string,
  figures: Partial<CashFlowRow> = {},
): CashFlowRow => ({
  year: '2026',
  month: String(month),
  account,
  'sum(position)': position,
  ...figures,
});
const converted = (value: string | null, unconverted: string[] = []) => ({
  converted: value,
  unconverted,
});

beforeEach(() => {
  charts.length = 0;
  selectedLedger.set('');
  selectedReportYear.set(2026);
});
afterEach(cleanup);

describe('cash flow', () => {
  it('draws a ledger holding a second currency in its operating one', async () => {
    answer(
      [
        row(1, 'Expenses:Fees', '5.00 CHF', converted(null, ['5.00 CHF'])),
        row(2, 'Income:Consulting', '-1350.00 EUR', converted('-1485.00')),
        row(2, 'Expenses:Food', '40.98 USD', converted('40.98')),
        row(2, 'Expenses:Travel', '97.00 EUR, 12.00 USD', converted('118.70')),
        row(2, 'Expenses:Fees', '5.00 CHF, 3.00 USD', converted('3.00', ['5.00 CHF'])),
      ],
      'USD',
    );
    render(CashFlowPage);
    expect(await screen.findByText('Feb 2026')).toBeTruthy();
    expect(screen.getByText('1,485.00 USD')).toBeTruthy();
    expect(screen.getByText('162.68 USD')).toBeTruthy();
    expect(screen.getByText('1,322.32 USD')).toBeTruthy();
    expect(screen.getByText('Expenses:Fees: 5.00 CHF')).toBeTruthy();
    expect(screen.getByText(/also left out in Jan 2026/)).toBeTruthy();
    const { labels, datasets } = charts.at(-1)!.data;
    expect(labels).toEqual(['Jan 2026', 'Feb 2026']);
    expect(datasets[0].data).toEqual([0, 1485]);
  });

  it('counts a refund larger than the spending against the expenses', async () => {
    answer(
      [
        row(3, 'Income:Salary', '-1000.00 USD'),
        row(3, 'Expenses:Rent', '500.00 USD'),
        row(3, 'Expenses:Travel', '-150.00 USD'),
      ],
      'USD',
    );
    render(CashFlowPage);
    expect(await screen.findByText('350.00 USD')).toBeTruthy();
    expect(screen.getByText('650.00 USD')).toBeTruthy();
    // A share of the total means nothing for a refund.
    expect(screen.getByText('-150.00 USD')).toBeTruthy();
    expect(screen.getByText('1,000.00 USD (100.0%)')).toBeTruthy();
    // One currency: nothing was converted, so there is nothing to explain.
    expect(screen.queryByText(/^In USD/)).toBeNull();
  });

  it("labels the axis in the ledger's currency", async () => {
    answer([row(3, 'Income:Salary', '-4000.00 PLN')], 'PLN');
    render(CashFlowPage);
    await screen.findByText('Mar 2026');
    const tick = charts.at(-1)!.options.scales.y.ticks.callback;
    expect([tick(4000), tick(-500)]).toEqual(['4K', '-500']);
    cleanup();

    answer([row(3, 'Income:Salary', '-4000.00 USD')], 'USD');
    render(CashFlowPage);
    await screen.findByText('Mar 2026');
    const usd = charts.at(-1)!.options.scales.y.ticks.callback;
    expect([usd(4000), usd(-500)]).toEqual(['$4K', '-$500']);
  });
});
