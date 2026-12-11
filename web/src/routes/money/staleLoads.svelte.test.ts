import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { createRawSnippet, tick } from 'svelte';
import { get } from 'svelte/store';
import { __history } from '../../../vitest-stubs/app-navigation';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

// ISSUE-1142: every money page that reloads on a filter takes a `latest()`
// token, so an answer for a filter already left never lands over the newer one.

const charts = vi.hoisted(() => [] as { data: { datasets: { label: string }[] } }[]);
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('chart.js', () => ({
  Chart: class {
    static register() {}
    constructor(_canvas: unknown, config: (typeof charts)[number]) {
      charts.push(config);
    }
    destroy() {}
  },
  ArcElement: class {},
  BarController: class {},
  BarElement: class {},
  CategoryScale: class {},
  DoughnutController: class {},
  Legend: class {},
  LineController: class {},
  LineElement: class {},
  LinearScale: class {},
  PointElement: class {},
  Tooltip: class {},
}));
vi.mock('$lib/money/api', async (original) => ({
  ...(await original<typeof import('$lib/money/api')>()),
  checkLedger: vi.fn(),
  getAccounts: vi.fn(),
  getCashFlow: vi.fn(),
  getLedgers: vi.fn(),
  getPortfolioHistory: vi.fn(),
  getPortfolioSnapshots: vi.fn(),
  getPortfolioSummary: vi.fn(),
  getPostings: vi.fn(),
  getReport: vi.fn(),
  getTransactions: vi.fn(),
}));

import {
  checkLedger,
  getAccounts,
  getCashFlow,
  getLedgers,
  getPortfolioHistory,
  getPortfolioSnapshots,
  getPortfolioSummary,
  getPostings,
  getReport,
  getTransactions,
  type AccountRow,
  type PortfolioSummary,
} from '$lib/money/api';
import { selectedLedger } from '$lib/money/stores/ledger';
import { filterText, selectedAccount, selectedYear } from '$lib/money/stores/transactions';
import {
  portfolioGroup,
  portfolioGroupBy,
  portfolioKnownGroups,
} from '$lib/money/stores/portfolio';
import type { User } from '$lib/api';
import Harness from '$lib/currentUserHarness.test.svelte';
import MoneyLayout from './+layout.svelte';
import TransactionsLayout from './transactions/+layout.svelte';
import TransactionsPage from './transactions/+page.svelte';
import AccountsPage from './accounts/+page.svelte';
import IncomeStatementPage from './reports/income-statement/+page.svelte';
import BalanceSheetPage from './reports/balance-sheet/+page.svelte';
import CashFlowPage from './reports/cash-flow/+page.svelte';
import PortfolioOverviewPage from './portfolio/overview/+page.svelte';
import PortfolioHistoryPage from './portfolio/history/+page.svelte';

/** A request held open until the test releases it. */
function held<T>() {
  let release!: (value: T) => void;
  const promise = new Promise<T>((resolve) => (release = resolve));
  return { promise, release };
}

/** Let a released answer run through the page before asserting on it. */
async function settle() {
  await new Promise((r) => setTimeout(r, 20));
  await tick();
}

const accounts = (...names: string[]) => ({
  status: 'ok',
  accounts: names.map((account): AccountRow => ({ account, 'sum(position)': '1.00 USD' })),
});

const report = (...names: string[]) => ({
  status: 'ok',
  report_type: 'report',
  year: 2026,
  row_count: names.length,
  results: names.map((account): AccountRow => ({ account, 'sum(position)': '1.00 USD' })),
});

const txns = (payee: string, date: string) => ({
  status: 'ok',
  transactions: [{ date, payee, narration: '', account: 'Assets:Checking', position: '1 USD' }],
  total: 1,
  page: 1,
  per_page: 100,
});

function summary(groups: string[], positions: number): PortfolioSummary {
  return {
    snapshot_id: 1,
    exported_at: '2026-01-01T00:00:00Z',
    exported_at_estimated: false,
    total_value: 100,
    position_count: positions,
    by_asset_class: [],
    by_account: [],
    by_account_type: [],
    by_group: groups.map((key) => ({ key, value: 1, pct: 1 })),
    by_geography: [],
    holdings: [],
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  charts.length = 0;
  __history.reset('/istota/money/transactions/');
  selectedLedger.set('');
  selectedYear.set(2026);
  selectedAccount.set('');
  filterText.set('');
  portfolioGroup.set('');
  portfolioGroupBy.set('total');
  portfolioKnownGroups.set([]);
  vi.mocked(getAccounts).mockResolvedValue(accounts('Assets:Checking'));
  vi.mocked(getTransactions).mockResolvedValue(txns('Initial', '2026-01-01') as never);
});
afterEach(cleanup);

describe('transactions', () => {
  const mount = () =>
    render(Harness, {
      layout: TransactionsLayout,
      component: TransactionsPage,
      user: { username: 'alice' } as User,
    });

  it('a slow earlier filter answer does not overwrite the later one', async () => {
    mount();
    await waitFor(() => expect(document.body.textContent).toContain('Initial'));

    const allYears = held<unknown>();
    vi.mocked(getTransactions).mockImplementationOnce(() => allYears.promise as never);
    selectedYear.set(0);
    await tick();
    vi.mocked(getTransactions).mockResolvedValueOnce(txns('Only2025', '2025-03-01') as never);
    selectedYear.set(2025);
    await waitFor(() => expect(document.body.textContent).toContain('Only2025'));

    allYears.release(txns('FromAllYears', '2019-05-05'));
    await settle();
    expect(document.body.textContent).not.toContain('FromAllYears');
    expect(document.body.textContent).toContain('Only2025');
  });

  it("a row's postings from the ledger left behind are not reused", async () => {
    const row = {
      date: '2026-08-20',
      payee: 'Example merchant',
      narration: 'Example purchase',
      account: 'Expenses:Supplies',
      position: '20 USD',
    };
    vi.mocked(getTransactions).mockResolvedValue({
      status: 'ok',
      transactions: [row],
      total: 1,
      page: 1,
      per_page: 100,
    } as never);
    const oldPostings = held<unknown>();
    vi.mocked(getPostings).mockImplementation(((opts?: { ledger?: string }) =>
      opts?.ledger === 'new'
        ? Promise.resolve({ status: 'ok', postings: [{ account: 'Assets:NewWallet' }] })
        : oldPostings.promise) as never);
    mount();
    const name = /Example merchant Example purchase/;
    await fireEvent.click(await screen.findByRole('button', { name }));
    expect(getPostings).toHaveBeenCalledTimes(1);
    selectedLedger.set('new');
    await waitFor(() =>
      expect(getTransactions).toHaveBeenLastCalledWith(expect.objectContaining({ ledger: 'new' })),
    );
    await settle();

    oldPostings.release({ status: 'ok', postings: [{ account: 'Assets:OldWallet' }] });
    await settle();
    await fireEvent.click(await screen.findByRole('button', { name }));
    await screen.findByRole('button', { name: 'Assets:NewWallet' });
    expect(screen.queryByRole('button', { name: 'Assets:OldWallet' })).toBeNull();
    expect(getPostings).toHaveBeenCalledTimes(2);
  });

  it("the sidebar keeps the newer ledger's accounts", async () => {
    const oldLedger = held<unknown>();
    vi.mocked(getAccounts).mockImplementation(((opts?: { ledger?: string }) =>
      opts?.ledger === 'old'
        ? oldLedger.promise
        : Promise.resolve(
            accounts(opts?.ledger === 'new' ? 'Assets:NewLedger' : 'Assets:Checking'),
          )) as never);
    mount();
    await screen.findByRole('button', { name: 'Checking' });
    selectedLedger.set('old');
    await tick();
    selectedLedger.set('new');
    await screen.findByRole('button', { name: 'NewLedger' });

    oldLedger.release(accounts('Assets:OldLedger'));
    await settle();
    expect(screen.queryByRole('button', { name: 'OldLedger' })).toBeNull();
    expect(screen.getByRole('button', { name: 'NewLedger' })).toBeTruthy();
  });
});

describe('ledger pages that reload on the year', () => {
  it('accounts keeps the later year', async () => {
    const allYears = held<unknown>();
    vi.mocked(getAccounts).mockImplementation(((opts?: { year?: number }) =>
      opts?.year === undefined
        ? allYears.promise
        : Promise.resolve(accounts(`Assets:Year${opts.year}`))) as never);
    render(AccountsPage);
    await screen.findByText('Year2026');
    selectedYear.set(0);
    await tick();
    selectedYear.set(2025);
    await screen.findByText('Year2025');

    allYears.release(accounts('Assets:FromAllYears'));
    await settle();
    expect(screen.queryByText('FromAllYears')).toBeNull();
    expect(screen.getByText('Year2025')).toBeTruthy();
  });

  it('the income statement keeps the later year', async () => {
    const allYears = held<unknown>();
    vi.mocked(getReport).mockImplementation(((_type: string, opts?: { year?: number }) =>
      opts?.year === undefined
        ? allYears.promise
        : Promise.resolve(report(`Income:Year${opts.year}`))) as never);
    render(IncomeStatementPage);
    await screen.findByText('Year2026');
    selectedYear.set(0);
    await tick();
    selectedYear.set(2025);
    await screen.findByText('Year2025');

    allYears.release(report('Income:FromAllYears'));
    await settle();
    expect(screen.queryByText('FromAllYears')).toBeNull();
    expect(screen.getByText('Year2025')).toBeTruthy();
  });

  it('cash flow keeps the later year', async () => {
    const allYears = held<unknown>();
    const flow = (year: number) => ({
      status: 'ok',
      report_type: 'cash-flow',
      year,
      row_count: 1,
      results: [
        { year: String(year), month: '3', account: 'Income:Salary', 'sum(position)': '-1 USD' },
      ],
    });
    vi.mocked(getCashFlow).mockImplementation(((opts?: { year?: number }) =>
      opts?.year === undefined ? allYears.promise : Promise.resolve(flow(opts.year))) as never);
    render(CashFlowPage);
    await screen.findByText('Mar 2026');
    selectedYear.set(0);
    await tick();
    selectedYear.set(2025);
    await screen.findByText('Mar 2025');

    allYears.release(flow(2019));
    await settle();
    expect(screen.queryByText('Mar 2019')).toBeNull();
    expect(screen.getByText('Mar 2025')).toBeTruthy();
  });
});

describe('ledger pages that reload on the ledger', () => {
  it('the balance sheet keeps the later ledger', async () => {
    const oldLedger = held<unknown>();
    vi.mocked(getReport).mockImplementation(((_type: string, opts?: { ledger?: string }) =>
      opts?.ledger === 'old'
        ? oldLedger.promise
        : Promise.resolve(report(`Assets:Ledger${opts?.ledger || 'Default'}`))) as never);
    render(BalanceSheetPage);
    await screen.findByText('LedgerDefault');
    selectedLedger.set('old');
    await tick();
    selectedLedger.set('new');
    await screen.findByText('Ledgernew');

    oldLedger.release(report('Assets:LedgerOld'));
    await settle();
    expect(screen.queryByText('LedgerOld')).toBeNull();
    expect(screen.getByText('Ledgernew')).toBeTruthy();
  });

  it("the money shell keeps the later ledger's error count", async () => {
    vi.mocked(getLedgers).mockResolvedValue([]);
    const oldLedger = held<unknown>();
    vi.mocked(checkLedger).mockImplementation(((opts?: { ledger?: string }) =>
      opts?.ledger === 'old'
        ? oldLedger.promise
        : Promise.resolve({ status: 'ok', error_count: 0, errors: [] })) as never);
    render(MoneyLayout, {
      children: createRawSnippet(() => ({ render: () => '<div></div>' })),
    });
    await waitFor(() => expect(checkLedger).toHaveBeenCalled());
    selectedLedger.set('old');
    await tick();
    selectedLedger.set('new');
    await waitFor(() =>
      expect(checkLedger).toHaveBeenLastCalledWith(expect.objectContaining({ ledger: 'new' })),
    );
    await settle();

    oldLedger.release({ status: 'ok', error_count: 5, errors: ['broken'] });
    await settle();
    expect(screen.queryByText(/5 errors/)).toBeNull();
  });
});

describe('portfolio', () => {
  it('the overview keeps the later group and its known groups', async () => {
    const groupA = held<unknown>();
    vi.mocked(getPortfolioSummary).mockImplementation(((opts?: { group?: string }) =>
      opts?.group === 'A'
        ? groupA.promise
        : Promise.resolve({ status: 'ok', summary: summary(['A', 'B'], 7) })) as never);
    render(PortfolioOverviewPage);
    await screen.findByText(/7 positions/);
    expect(get(portfolioKnownGroups)).toEqual(['A', 'B']);
    portfolioGroup.set('A');
    await tick();
    portfolioGroup.set('');
    await waitFor(() => expect(getPortfolioSummary).toHaveBeenCalledTimes(3));
    await settle();

    groupA.release({ status: 'ok', summary: summary(['A'], 3) });
    await settle();
    expect(screen.queryByText(/3 positions/)).toBeNull();
    expect(screen.getByText(/7 positions/)).toBeTruthy();
    expect(get(portfolioKnownGroups)).toEqual(['A', 'B']);
  });

  it("the overview does not take a group's narrowed answer as every group's", async () => {
    const all = held<unknown>();
    vi.mocked(getPortfolioSummary)
      .mockResolvedValueOnce({ status: 'ok', summary: summary(['A', 'B'], 7) })
      .mockResolvedValueOnce({ status: 'ok', summary: summary(['A'], 3) })
      .mockImplementationOnce(() => all.promise as never);
    render(PortfolioOverviewPage);
    await screen.findByText(/7 positions/);
    portfolioGroup.set('A');
    await screen.findByText(/3 positions/);
    portfolioGroup.set('');
    await settle();
    // Back on All, the narrowed summary is still on screen until All answers.
    expect(get(portfolioKnownGroups)).toEqual(['A', 'B']);

    all.release({ status: 'ok', summary: summary(['A', 'B', 'C'], 9) });
    await screen.findByText(/9 positions/);
    expect(get(portfolioKnownGroups)).toEqual(['A', 'B', 'C']);
  });

  it('the history keeps the later group-by', async () => {
    vi.mocked(getPortfolioSnapshots).mockResolvedValue({
      status: 'ok',
      snapshots: [
        {
          id: 1,
          exported_at: '2026-01-01T00:00:00Z',
          exported_at_estimated: false,
          imported_at: '2026-01-01T00:00:00Z',
          source: 'csv',
          source_file: null,
          position_count: 1,
          total_value: 1,
        },
      ],
    });
    const point = (group: string) => ({
      snapshot_id: 1,
      exported_at: '2026-01-01T00:00:00Z',
      exported_at_estimated: false,
      total: 1,
      groups: { [group]: 1 },
    });
    const byGroup = held<unknown>();
    vi.mocked(getPortfolioHistory).mockImplementation(((opts?: { groupBy?: string }) =>
      opts?.groupBy === 'group'
        ? byGroup.promise
        : Promise.resolve({
            status: 'ok',
            group_by: opts?.groupBy ?? 'total',
            series: [point('Equity')],
          })) as never);
    render(PortfolioHistoryPage);
    await waitFor(() => expect(charts.length).toBeGreaterThan(0));
    portfolioGroupBy.set('group');
    await tick();
    portfolioGroupBy.set('asset_class');
    await waitFor(() =>
      expect(charts.at(-1)?.data.datasets.map((d) => d.label)).toEqual(['Equity']),
    );

    byGroup.release({ status: 'ok', group_by: 'group', series: [point('Stale')] });
    await settle();
    expect(charts.at(-1)?.data.datasets.map((d) => d.label)).toEqual(['Equity']);
  });
});
