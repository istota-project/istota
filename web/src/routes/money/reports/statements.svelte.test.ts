import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';

vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('$lib/money/api', async (original) => ({
  ...(await original<typeof import('$lib/money/api')>()),
  getAccounts: vi.fn(),
  getReport: vi.fn(),
}));

import { get } from 'svelte/store';
import { getAccounts, getReport, type AccountRow } from '$lib/money/api';
import { selectedLedger } from '$lib/money/stores/ledger';
import { selectedYear } from '$lib/money/stores/transactions';
import { accountFilter, showEmptyAccounts } from '$lib/money/stores/accounts';
import BalanceSheetPage from './balance-sheet/+page.svelte';
import IncomeStatementPage from './income-statement/+page.svelte';

// Read before any test sets it: the store is the reports' only default.
const initialYear = get(selectedYear);

const row = (account: string, sum = '1.00 USD'): AccountRow => ({ account, 'sum(position)': sum });

beforeEach(() => {
  vi.clearAllMocks();
  selectedLedger.set('');
  selectedYear.set(2026);
  accountFilter.set('');
  showEmptyAccounts.set(false);
});
afterEach(cleanup);

it('opens the reports on all years', () => {
  expect(initialYear).toBe(0);
});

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

describe('figures in the ledger currency', () => {
  const single = {
    status: 'ok',
    operating_currency: 'USD',
    accounts: [row('Assets:Checking', '500.00 USD'), row('Income:Salary', '-500.00 USD')],
  };
  const held = {
    status: 'ok',
    operating_currency: 'PLN',
    rate_date: '2026-07-01',
    translation: '-200.00',
    translation_unavailable: [],
    accounts: [
      { ...row('Assets:USD', '1000.00 USD'), converted: '4200.00', unconverted: [] },
      { ...row('Assets:Wise', '50.00 CHF'), converted: null, unconverted: ['50.00 CHF'] },
      { ...row('Income:Consulting', '-1000.00 USD'), converted: '-4000.00', unconverted: [] },
    ],
  };

  it('hides the column for a single-currency ledger', async () => {
    vi.mocked(getAccounts).mockResolvedValue(single);
    render(BalanceSheetPage);
    await screen.findByText('Checking');
    expect(screen.queryByText(/^In USD/)).toBeNull();
    expect(screen.queryByText('Currency translation (unrealized)')).toBeNull();
  });

  it('shows the balance sheet in the operating currency with the translation row', async () => {
    vi.mocked(getAccounts).mockResolvedValue(held);
    render(BalanceSheetPage);
    expect((await screen.findAllByText('In PLN')).length).toBeGreaterThan(0);
    expect(screen.getByText('4,200.00')).toBeTruthy();
    expect(screen.getByText('Currency translation (unrealized)')).toBeTruthy();
    // A gain: the equity credit shown as a positive equity figure.
    expect(screen.getByText('200.00')).toBeTruthy();
    expect(screen.getByText('Assets:Wise: 50.00 CHF')).toBeTruthy();
    expect(screen.getByText(/balances at the rates of 2026-07-01/)).toBeTruthy();
  });

  it.each(['0.0013', '0'])('shows a translation of %s without a sign', async (translation) => {
    vi.mocked(getAccounts).mockResolvedValue({ ...held, translation });
    render(BalanceSheetPage);
    const label = await screen.findByText('Currency translation (unrealized)');
    expect(label.nextElementSibling?.textContent?.trim()).toBe('0.00');
  });

  it('says when the translation has no rate', async () => {
    vi.mocked(getAccounts).mockResolvedValue({
      ...held,
      translation: null,
      translation_unavailable: ['CHF'],
    });
    render(BalanceSheetPage);
    expect(await screen.findByText('Unavailable')).toBeTruthy();
    expect(screen.getByText(/needs a rate or a cost for CHF/)).toBeTruthy();
  });

  it('totals the income statement in the operating currency', async () => {
    vi.mocked(getAccounts).mockResolvedValue(held);
    render(IncomeStatementPage);
    expect((await screen.findAllByText('In PLN')).length).toBeGreaterThan(0);
    expect(screen.getAllByText('4,000.00 PLN').length).toBeGreaterThan(0);
  });
});

describe('a ledger with no operating currency', () => {
  const mixed = {
    status: 'ok',
    operating_currency: null,
    accounts: [
      row('Assets:Checking', '500.00 USD'),
      row('Assets:Wise', '50.00 EUR'),
      row('Income:Salary', '-500.00 USD'),
      row('Expenses:Rent', '80.00 USD'),
      row('Expenses:Travel', '-30.00 USD'),
      row('Expenses:Train', '20.00 EUR'),
    ],
  };

  it('counts one currency in the balance sheet and names the rest', async () => {
    vi.mocked(getAccounts).mockResolvedValue(mixed);
    render(BalanceSheetPage);
    expect(await screen.findByText('Assets:Wise: 50.00 EUR')).toBeTruthy();
    expect(screen.getByText(/the totals count USD only/)).toBeTruthy();
    expect(screen.queryByText('In USD')).toBeNull();
  });

  it('counts a refund against the expenses of the income statement', async () => {
    vi.mocked(getAccounts).mockResolvedValue(mixed);
    render(IncomeStatementPage);
    expect(await screen.findByText('Expenses:Train: 20.00 EUR')).toBeTruthy();
    expect(screen.getByText('50.00 USD')).toBeTruthy();
    expect(screen.getByText('450.00 USD')).toBeTruthy();
  });
});

it('lists an account whose reversal at another rate still moves the total', async () => {
  vi.mocked(getAccounts).mockResolvedValue({
    status: 'ok',
    operating_currency: 'USD',
    rate_date: '2026-07-01',
    accounts: [
      { ...row('Expenses:Travel', ''), converted: '-10.00', unconverted: [] },
      { ...row('Expenses:Food', '40.00 USD'), converted: '40.00', unconverted: [] },
      { ...row('Expenses:Gifts', ''), converted: null, unconverted: [] },
    ],
  });
  render(IncomeStatementPage);
  expect(await screen.findByText('30.00 USD')).toBeTruthy();
  expect(screen.getByText('Travel')).toBeTruthy();
  expect(screen.getByText('-10.00')).toBeTruthy();
  expect(screen.queryByText('Gifts')).toBeNull();
});

it('shows no currency translation for a ledger holding shares alone', async () => {
  vi.mocked(getAccounts).mockResolvedValue({
    status: 'ok',
    operating_currency: 'USD',
    rate_date: '2026-07-01',
    accounts: [
      { ...row('Assets:Broker', '3 VTI {100.00 USD}'), converted: '300.00', unconverted: [] },
      { ...row('Assets:Checking', '700.00 USD'), converted: '700.00', unconverted: [] },
    ],
  });
  render(BalanceSheetPage);
  expect((await screen.findAllByText('1,000.00 USD')).length).toBeGreaterThan(0);
  expect(screen.queryByText('Currency translation (unrealized)')).toBeNull();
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
