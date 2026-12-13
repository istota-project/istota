import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';

vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('$lib/money/api', async (original) => ({
  ...(await original<typeof import('$lib/money/api')>()),
  getAccounts: vi.fn(),
  getReport: vi.fn(),
}));

import { getAccounts, getReport, type AccountRow } from '$lib/money/api';
import { selectedLedger } from '$lib/money/stores/ledger';
import { selectedYear } from '$lib/money/stores/transactions';
import { accountFilter, showEmptyAccounts } from '$lib/money/stores/accounts';
import BalanceSheetPage from './balance-sheet/+page.svelte';
import IncomeStatementPage from './income-statement/+page.svelte';

const row = (account: string, sum = '1.00 USD'): AccountRow => ({ account, 'sum(position)': sum });

beforeEach(() => {
  vi.clearAllMocks();
  selectedLedger.set('');
  selectedYear.set(2026);
  accountFilter.set('');
  showEmptyAccounts.set(false);
});
afterEach(cleanup);

describe('balance sheet', () => {
  it('shows the balances at the end of the selected year', async () => {
    const rows = (year?: number) => [row(`Assets:Year${year ?? 'All'}`)];
    vi.mocked(getAccounts).mockImplementation((async (opts?: { year?: number }) => ({
      status: 'ok',
      accounts: rows(opts?.year),
    })) as never);
    vi.mocked(getReport).mockImplementation((async (_type: string, opts?: { year?: number }) => ({
      status: 'ok',
      report_type: 'balance-sheet',
      year: opts?.year ?? null,
      row_count: 1,
      results: rows(opts?.year),
    })) as never);
    selectedYear.set(2025);
    render(BalanceSheetPage);
    expect(await screen.findByText('Year2025')).toBeTruthy();
    expect(screen.queryByText('YearAll')).toBeNull();
  });
});

describe('income statement accounts', () => {
  const statement = [
    row('Income:Salary', '-1000.00 USD'),
    row('Income:Interest', ''),
    row('Expenses:Food', ''),
    row('Expenses:Food:Groceries', '40.00 USD'),
    row('Expenses:Food:Restaurants', '25.00 USD'),
    row('Expenses:Rent', '900.00 USD'),
    row('Assets:Checking', '500.00 USD'),
  ];

  beforeEach(() => {
    vi.mocked(getAccounts).mockResolvedValue({ status: 'ok', accounts: statement });
  });

  const names = () =>
    screen.queryAllByRole('button').filter((b) => b.classList.contains('record-name'));
  const shown = () => names().map((b) => b.textContent);

  it('hides accounts with nothing in the period until asked', async () => {
    render(IncomeStatementPage);
    await screen.findByText('Salary');
    expect(screen.queryByText('Interest')).toBeNull();
    // A parent with no postings of its own stays, as the branch for its children.
    expect(shown()).toContain('Food');

    await fireEvent.click(screen.getByRole('checkbox', { name: 'Show empty accounts' }));
    expect(await screen.findByText('Interest')).toBeTruthy();
    // The totals count only what was posted.
    expect(screen.getByText('965.00 USD')).toBeTruthy();
  });

  it('filters to the matching branches and keeps the totals whole', async () => {
    render(IncomeStatementPage);
    await screen.findByText('Salary');
    await fireEvent.input(screen.getByRole('searchbox', { name: 'Filter accounts' }), {
      target: { value: 'food' },
    });
    expect(shown()).toEqual(['Expenses', 'Food', 'Groceries', 'Restaurants']);
    expect(screen.getByText('965.00 USD')).toBeTruthy();
  });

  it('collapses a branch', async () => {
    render(IncomeStatementPage);
    await screen.findByText('Groceries');
    const toggle = screen.getByRole('button', { name: 'Food sub-accounts' });
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    await fireEvent.click(toggle);
    expect(screen.queryByText('Groceries')).toBeNull();
    expect(shown()).toContain('Rent');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
  });

  it('leaves balance-sheet accounts out', async () => {
    render(IncomeStatementPage);
    await screen.findByText('Salary');
    expect(screen.queryByText('Checking')).toBeNull();
  });
});
